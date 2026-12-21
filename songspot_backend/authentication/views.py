import hashlib
import logging
import smtplib
import time
from datetime import timedelta
from typing import cast

from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.tokens import default_token_generator
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, QueryDict
from rest_framework import status
from rest_framework.request import Request
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework_simplejwt.tokens import RefreshToken
from django.shortcuts import render
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.state import token_backend
from rest_framework_simplejwt.exceptions import TokenBackendError, TokenError
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.views import View
from django.core.mail import EmailMessage
import json
from urllib.parse import urlencode
from .models import BugReport, User as UserModel, UserDevicePushToken
from .serializers import (
    BugReportSerializer,
    UserRegistrationSerializer,
    UserSerializer,
    UserProfileSerializer,
    LoginSerializer,
    PushDeviceRegisterSerializer,
    PushDeviceUnregisterSerializer,
    ChangeEmailSerializer,
    ChangePasswordSerializer,
    DeleteAccountSerializer,
    PasswordResetRequestSerializer,
)
from songspot.throttling import AuthRateThrottle, BugReportRateThrottle, PasswordResetRateThrottle
from songspot.api_errors import error_response, ErrorCode
from .utils import normalize_locale as _normalize_locale

User = get_user_model()
logger = logging.getLogger(__name__)


def _blacklist_outstanding_tokens(user: UserModel) -> None:
    outstanding = OutstandingToken.objects.filter(user=user)
    for token in outstanding:
        try:
            token.blacklistedtoken
        except Exception:
            from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
            BlacklistedToken.objects.get_or_create(token=token)


def _password_reset_copy(lang: str) -> dict[str, str]:
    if lang == 'fr':
        return {
            'email_subject': 'Reinitialisez votre mot de passe SongSpot',
            'email_body': (
                "Bonjour,\n\n"
                "Nous avons recu une demande de reinitialisation du mot de passe de votre compte SongSpot.\n\n"
                "Choisissez un nouveau mot de passe ici :\n"
                "{reset_url}\n\n"
                "Si vous n'etes pas a l'origine de cette demande, vous pouvez ignorer cet email.\n"
            ),
            'request_success': (
                "Si un compte existe avec cette adresse email, un email de reinitialisation vient d'etre envoye."
            ),
            'page_title': 'SongSpot | Reinitialiser le mot de passe',
            'eyebrow': 'Compte',
            'heading': 'Choisissez un nouveau mot de passe',
            'intro': 'Entrez votre nouveau mot de passe pour finaliser la reinitialisation de votre compte SongSpot.',
            'new_password_label': 'Nouveau mot de passe',
            'confirm_password_label': 'Confirmer le nouveau mot de passe',
            'submit_button': 'Mettre a jour le mot de passe',
            'success_heading': 'Mot de passe mis a jour',
            'success_message': "Votre mot de passe a bien ete reinitialise. Vous pouvez maintenant retourner dans l'app et vous connecter.",
            'invalid_heading': 'Lien invalide ou expire',
            'invalid_message': "Ce lien de reinitialisation n'est plus valide. Demandez un nouvel email depuis l'ecran de connexion.",
        }

    return {
        'email_subject': 'Reset your SongSpot password',
        'email_body': (
            "Hello,\n\n"
            "We received a request to reset the password for your SongSpot account.\n\n"
            "Choose a new password here:\n"
            "{reset_url}\n\n"
            "If you did not request this, you can ignore this email.\n"
        ),
        'request_success': (
            'If an account exists for that email address, a password reset email has been sent.'
        ),
        'page_title': 'SongSpot | Reset Password',
        'eyebrow': 'Account',
        'heading': 'Choose a new password',
        'intro': 'Enter your new password to finish resetting your SongSpot account.',
        'new_password_label': 'New password',
        'confirm_password_label': 'Confirm new password',
        'submit_button': 'Update password',
        'success_heading': 'Password updated',
        'success_message': 'Your password has been reset successfully. You can now go back to the app and sign in.',
        'invalid_heading': 'Invalid or expired link',
        'invalid_message': 'This password reset link is no longer valid. Please request a new email from the login screen.',
    }


def _build_password_reset_url(request: Request, uidb64: str, token: str, lang: str) -> str:
    path = reverse(
        'password_reset_confirm',
        kwargs={'uidb64': uidb64, 'token': token},
    )
    base_url = getattr(settings, 'PASSWORD_RESET_BASE_URL', '').strip()
    if base_url:
        reset_url = f"{base_url.rstrip('/')}{path}"
    else:
        reset_url = request.build_absolute_uri(path)

    query = urlencode({'lang': lang})
    separator = '&' if '?' in reset_url else '?'
    return f'{reset_url}{separator}{query}'


def _password_reset_email_cooldown_key(email: str) -> str:
    digest = hashlib.sha256(email.encode('utf-8')).hexdigest()
    return f'password_reset_email:{digest}'


def _set_password_form(
    user: UserModel, data: QueryDict | None, copy: dict[str, str],
) -> SetPasswordForm:
    form = SetPasswordForm(user, data=data)
    form.fields['new_password1'].label = copy['new_password_label']
    form.fields['new_password2'].label = copy['confirm_password_label']
    form.fields['new_password1'].widget.attrs.update(
        {
            'class': 'reset-input',
            'placeholder': copy['new_password_label'],
            'autocomplete': 'new-password',
        }
    )
    form.fields['new_password2'].widget.attrs.update(
        {
            'class': 'reset-input',
            'placeholder': copy['confirm_password_label'],
            'autocomplete': 'new-password',
        }
    )
    return form


def _get_user_from_uid(uidb64: str) -> UserModel | None:
    try:
        user_id = force_str(urlsafe_base64_decode(uidb64))
        return User.objects.get(pk=user_id)
    except (TypeError, ValueError, OverflowError, ValidationError, User.DoesNotExist):
        return None

# How stale `last_login` may get before a token refresh writes it again. A
# player's app refreshes its access token every hour it is open; one write per
# player per hour is plenty to count who is active, and spares a write on every
# refresh.
LAST_LOGIN_RESOLUTION = timedelta(hours=1)


def _touch_last_login(user_id: object) -> None:
    """
    Record that this player is using the app.

    The app signs in once and then lives on refresh tokens for up to 90 days,
    so the login form alone left `last_login` empty for nearly everyone and the
    admin could not tell an active player from a lapsed one.
    """
    now = timezone.now()
    User.objects.filter(pk=user_id).filter(
        Q(last_login__isnull=True) | Q(last_login__lt=now - LAST_LOGIN_RESOLUTION),
    ).update(last_login=now)


class RegisterView(APIView):
    """
    Register a new user account.

    POST /api/auth/register/
    Body: {
        "email": "user@example.com",
        "username": "username",
        "password": "password123",
        "password_confirm": "password123"
    }

    Returns:
    - user: user details
    - tokens: access and refresh tokens

    Rate limited: 5 requests per minute
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthRateThrottle]

    def post(self, request: Request) -> Response:
        serializer = UserRegistrationSerializer(data=request.data)
        if serializer.is_valid():
            try:
                # atomic() so the failed INSERT is rolled back on its own and
                # the surrounding transaction stays usable.
                with transaction.atomic():
                    user = serializer.save()
                _touch_last_login(user.pk)
            except IntegrityError:
                # The serializer's uniqueness check and this INSERT are not
                # atomic, so concurrent submits of the same email both pass
                # validation and the second one hits the unique constraint.
                # Report it the same way the validator would.
                return Response(
                    {'email': ['This email address is already in use.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            refresh = RefreshToken.for_user(user)

            return Response({
                'user': UserSerializer(user).data,
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                },
                'message': 'User registered successfully'
            }, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class LoginView(APIView):
    """
    Login with email and password.

    POST /api/auth/login/
    Body: {
        "email": "user@example.com",
        "password": "password123"
    }

    Returns:
    - user: user details
    - tokens: access token (valid 1 hour) and refresh token (valid 90 days)

    Note: Store both tokens securely on the mobile device.
    Use access token for API calls. When it expires, use refresh token to get new tokens.

    Rate limited: 5 requests per minute (prevents brute force)
    """
    permission_classes = [AllowAny]
    throttle_classes = [AuthRateThrottle]

    def post(self, request: Request) -> Response:
        serializer = LoginSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        email = serializer.validated_data['email']
        password = serializer.validated_data['password']

        user = authenticate(request, email=email, password=password)

        if user is not None:
            refresh = RefreshToken.for_user(user)
            _touch_last_login(user.pk)

            return Response({
                'user': UserSerializer(user).data,
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                },
                'message': 'Login successful'
            }, status=status.HTTP_200_OK)

        return error_response(
            code=ErrorCode.INVALID_CREDENTIALS,
            message='Invalid credentials',
            status_code=status.HTTP_401_UNAUTHORIZED,
        )


class PasswordResetRequestView(APIView):
    """
    Send a password reset email if the account exists.

    POST /api/auth/password-reset/request/
    Body: {
        "email": "user@example.com",
        "locale": "fr"
    }
    """

    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetRateThrottle]

    def post(self, request: Request) -> Response:
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data['email']
        lang = _normalize_locale(serializer.validated_data.get('locale'))
        copy = _password_reset_copy(lang)
        cooldown_seconds = max(
            int(getattr(settings, 'PASSWORD_RESET_EMAIL_COOLDOWN_SECONDS', 900)),
            0,
        )
        cooldown_key = _password_reset_email_cooldown_key(email)

        if cooldown_seconds and cache.get(cooldown_key):
            return Response(
                {'message': copy['request_success']},
                status=status.HTTP_200_OK,
            )

        users = User.objects.filter(email__iexact=email, is_active=True)
        try:
            for user in users:
                uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
                token = default_token_generator.make_token(user)
                reset_url = _build_password_reset_url(request, uidb64, token, lang)
                _send_with_retry(EmailMessage(
                    subject=copy['email_subject'],
                    body=copy['email_body'].format(reset_url=reset_url),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    to=[user.email],
                ))
        except Exception:
            logger.exception('Unable to send password reset email.')
            return error_response(
                code=ErrorCode.PASSWORD_RESET_UNAVAILABLE,
                message='Password reset email is currently unavailable.',
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if cooldown_seconds:
            cache.set(cooldown_key, True, timeout=cooldown_seconds)

        return Response(
            {'message': copy['request_success']},
            status=status.HTTP_200_OK,
        )


# Failures worth one more try: the relay (Brevo) now and then drops a
# connection it has just accepted, and the next attempt goes through. A refused
# login or a rejected address would fail the same way again, so those are not
# retried.
_TRANSIENT_SMTP_ERRORS = (
    smtplib.SMTPServerDisconnected,
    smtplib.SMTPConnectError,
    ConnectionError,
    TimeoutError,
)


def _send_with_retry(message: EmailMessage) -> None:
    """Send one email, trying a second time if the connection dropped."""
    try:
        message.send()
    except _TRANSIENT_SMTP_ERRORS:
        logger.warning('smtp_transient_failure retrying=1')
        time.sleep(1)
        message.send()


def _email_bug_report(report: BugReport, request: Request) -> None:
    """Send one bug report to BUG_REPORT_EMAIL, with what is needed to reproduce it."""
    user = report.user
    body = '\n'.join([
        report.message,
        '',
        '---',
        f'From: {f"{user.username} <{user.email}>" if user else "guest"}',
        f'App version: {report.app_version or "unknown"}',
        f'Platform: {report.platform or "unknown"}',
        f'Language: {report.locale or "unknown"}',
        f'User agent: {request.META.get("HTTP_USER_AGENT", "unknown")}',
        f'Sent: {report.created_at:%Y-%m-%d %H:%M} UTC',
        f'Report #{report.pk}',
    ])
    _send_with_retry(EmailMessage(
        subject=f'[SongSpot] Bug report #{report.pk} from {user.username if user else "a guest"}',
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[settings.BUG_REPORT_EMAIL],
        # Replying goes straight to the player, when they have an account.
        reply_to=[user.email] if user else None,
    ))


class BugReportView(APIView):
    """
    Receive a bug report from the app and email it to the developer.

    POST /api/auth/bug-report/
    Body: {
        "message": "The song never started after I picked Rock.",
        "app_version": "2.3.1 (50)",
        "platform": "android",
        "locale": "fr"
    }

    Open to guests as well as accounts, since both can run into a bug. The
    report is saved before the email is sent, so a mail failure still leaves
    it in the admin and the player still gets a confirmation.
    """

    permission_classes = [AllowAny]
    throttle_classes = [BugReportRateThrottle]

    def post(self, request: Request) -> Response:
        serializer = BugReportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        report = BugReport.objects.create(
            user=request.user if request.user.is_authenticated else None,
            message=data['message'],
            app_version=data.get('app_version', ''),
            platform=data.get('platform', ''),
            locale=data.get('locale', ''),
        )
        try:
            _email_bug_report(report, request)
        except Exception:
            logger.exception('Unable to email bug report %s.', report.pk)
        else:
            report.emailed = True
            report.save(update_fields=['emailed'])

        return Response({'id': report.pk}, status=status.HTTP_201_CREATED)


class RefreshTokenView(APIView):
    """
    Refresh the access token using a refresh token.

    POST /api/auth/token/refresh/
    Body: {
        "refresh": "your_refresh_token_here"
    }

    Returns:
    - access: new access token
    - refresh: new refresh token (rotated for security)

    Note: The old refresh token is automatically blacklisted for security.
    Store the new tokens and use them for subsequent requests.
    """
    permission_classes = [AllowAny]

    def post(self, request: Request) -> Response:
        # A JSON array body makes request.data a list, and .get() then raises
        # AttributeError (a 500) instead of answering 400. Reported, not fixed.
        refresh_token = request.data.get('refresh')  # type: ignore[union-attr]

        if not refresh_token:
            return error_response(
                code=ErrorCode.REFRESH_TOKEN_REQUIRED,
                message='Refresh token is required',
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        try:
            new_refresh = _rotate_refresh_token(refresh_token)
        except TokenError:
            return error_response(
                code=ErrorCode.INVALID_OR_EXPIRED_REFRESH_TOKEN,
                message='Invalid or expired refresh token',
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        _touch_last_login(new_refresh['user_id'])
        return Response(
            {'access': str(new_refresh.access_token), 'refresh': str(new_refresh)},
            status=status.HTTP_200_OK,
        )


# How long a refresh token that has just been replaced is still honoured.
# The app shares one refresh between concurrent requests only since September
# 2026, and a response lost on a bad network leaves the phone holding the
# token the server has already replaced. Either would log the player out on
# the spot; within this window they get a fresh pair instead. A token stolen
# and replayed later than this is refused.
REFRESH_REUSE_GRACE = timedelta(minutes=2)


def _rotate_refresh_token(raw: str) -> RefreshToken:
    """
    Swap a refresh token for a new one, blacklisting the old.

    ROTATE_REFRESH_TOKENS and BLACKLIST_AFTER_ROTATION were set, but this view
    used to hand the same token back, so a refresh token stayed usable for its
    whole 90 days however often it was used, and a stolen one could not be
    told apart from the player's. Raises TokenError when the token is invalid,
    expired, blacklisted outside the grace window, or names no active player.
    """
    try:
        old = RefreshToken(raw)
    except TokenError:
        old = _recently_rotated(raw)
    user = get_user_model().objects.filter(id=old['user_id'], is_active=True).first()
    if user is None:
        raise TokenError('No active user for this token')
    old.blacklist()
    # Only a token replaced here gets the grace window: one blacklisted by
    # logout must stop working at once.
    cache.add(_rotated_key(old['jti']), True, REFRESH_REUSE_GRACE.total_seconds())
    return RefreshToken.for_user(user)


def _rotated_key(jti: str) -> str:
    return f'auth:rotated:{jti}'


def _recently_rotated(raw: str) -> RefreshToken:
    """
    The token itself, if it is valid and was replaced by a refresh within the
    grace window.

    Re-raises TokenError otherwise. Signature, expiry and type are all checked
    by the full verification; only the blacklist check is skipped, and replaced
    by the window.
    """
    token = RefreshToken(raw, verify=False)
    token.verify_token_type()
    try:
        token_backend.decode(raw, verify=True)  # signature and expiry
    except TokenBackendError as exc:
        raise TokenError(str(exc)) from exc
    if not cache.get(_rotated_key(token['jti'])):
        raise TokenError('Token is blacklisted')
    return token


class LogoutView(APIView):
    """
    Logout the current user by blacklisting the refresh token.

    POST /api/auth/logout/
    Headers: Authorization: Bearer <access_token>
    Body: {
        "refresh": "your_refresh_token_here"
    }

    This blacklists the refresh token, preventing it from being used to get new access tokens.
    The mobile app should also delete both tokens from local storage.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request: Request) -> Response:
        try:
            # Same list-body AttributeError as RefreshTokenView.post.
            refresh_token = request.data.get('refresh')  # type: ignore[union-attr]

            if not refresh_token:
                return error_response(
                    code=ErrorCode.REFRESH_TOKEN_REQUIRED,
                    message='Refresh token is required',
                    status_code=status.HTTP_400_BAD_REQUEST,
                )

            token = RefreshToken(refresh_token)
            token.blacklist()

            return Response({
                'message': 'Logout successful. Tokens have been invalidated.'
            }, status=status.HTTP_200_OK)

        except TokenError:
            return error_response(
                code=ErrorCode.INVALID_TOKEN,
                message='Invalid token',
                status_code=status.HTTP_400_BAD_REQUEST,
            )


class UserProfileView(APIView):
    """
    Get the current authenticated user's profile.

    GET /api/auth/profile/
    Headers: Authorization: Bearer <access_token>

    Returns the authenticated user's details.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request: Request) -> Response:
        serializer = UserProfileSerializer(request.user)
        return Response(serializer.data, status=status.HTTP_200_OK)


class PushDeviceRegisterView(APIView):
    """
    Register or refresh the current device FCM token.

    POST /api/auth/push/devices/register/
    Headers: Authorization: Bearer <access_token>
    Body: {
        "token": "<fcm_token>",
        "platform": "ios|android",
        "device_id": "optional-stable-device-id",
        "device_name": "optional-friendly-name",
        "app_version": "optional-version",
        "daily_song_enabled": true,
        "messages_enabled": true
    }
    """

    permission_classes = [IsAuthenticated]

    def post(self, request: Request) -> Response:
        serializer = PushDeviceRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        now = timezone.now()

        defaults = {
            'user': request.user,
            'platform': data['platform'],
            'device_id': data.get('device_id') or None,
            'device_name': data.get('device_name', ''),
            'app_version': data.get('app_version', ''),
            'is_active': True,
            'daily_song_enabled': data.get('daily_song_enabled', True),
            'messages_enabled': data.get('messages_enabled', True),
            'last_seen_at': now,
        }

        with transaction.atomic():
            device, created = UserDevicePushToken.objects.update_or_create(
                token=data['token'],
                defaults=defaults,
            )

            if device.device_id:
                UserDevicePushToken.objects.filter(
                    # IsAuthenticated guarantees a real User here.
                    user=cast(UserModel, request.user),
                    platform=device.platform,
                    device_id=device.device_id,
                    is_active=True,
                ).exclude(id=device.id).update(is_active=False)

        return Response({
            'id': str(device.id),
            'created': created,
            'message': 'Push device registered',
        }, status=status.HTTP_200_OK)


class PushDeviceUnregisterView(APIView):
    """
    Deactivate an FCM token for this user.

    POST /api/auth/push/devices/unregister/
    Headers: Authorization: Bearer <access_token>
    Body: {
        "token": "<fcm_token>"
    }
    """

    permission_classes = [IsAuthenticated]

    def post(self, request: Request) -> Response:
        serializer = PushDeviceUnregisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data['token']

        updated = UserDevicePushToken.objects.filter(
            # IsAuthenticated guarantees a real User here.
            user=cast(UserModel, request.user),
            token=token,
            is_active=True,
        ).update(is_active=False)

        return Response({
            'deactivated': updated,
            'message': 'Push device unregistered',
        }, status=status.HTTP_200_OK)


class ChangeEmailView(APIView):
    """
    Change the current user's email address.

    POST /api/auth/change-email/
    Headers: Authorization: Bearer <access_token>
    Body: {
        "current_password": "secret",
        "new_email": "new@example.com"
    }
    """
    permission_classes = [IsAuthenticated]

    def post(self, request: Request) -> Response:
        serializer = ChangeEmailSerializer(
            data=request.data,
            context={'user': request.user},
        )
        serializer.is_valid(raise_exception=True)

        # IsAuthenticated guarantees a real User here.
        user = cast(UserModel, request.user)
        if not user.check_password(serializer.validated_data['current_password']):
            return error_response(
                code=ErrorCode.INVALID_PASSWORD,
                message='Invalid password.',
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        user.email = serializer.validated_data['new_email']
        user.save(update_fields=['email'])

        return Response(
            {'message': 'Email updated successfully.', 'email': user.email},
            status=status.HTTP_200_OK,
        )


class ChangePasswordView(APIView):
    """
    Change the current user's password.
    All existing refresh tokens are blacklisted on success (forces re-login).

    POST /api/auth/change-password/
    Headers: Authorization: Bearer <access_token>
    Body: {
        "current_password": "old_secret",
        "new_password": "new_secret",
        "confirm_new_password": "new_secret"
    }
    """
    permission_classes = [IsAuthenticated]

    def post(self, request: Request) -> Response:
        serializer = ChangePasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # IsAuthenticated guarantees a real User here.
        user = cast(UserModel, request.user)
        if not user.check_password(serializer.validated_data['current_password']):
            return error_response(
                code=ErrorCode.INVALID_CURRENT_PASSWORD,
                message='Invalid current password.',
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            user.set_password(serializer.validated_data['new_password'])
            user.save(update_fields=['password'])
            _blacklist_outstanding_tokens(user)

        return Response(
            {'message': 'Password updated successfully. Please log in again.'},
            status=status.HTTP_200_OK,
        )


class DataExportView(APIView):
    """
    Export all personal data for the current user (GDPR data portability).

    GET /api/auth/data/export/
    Headers: Authorization: Bearer <access_token>

    Returns a JSON file attachment with all user data.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request: Request) -> HttpResponse:
        from django.db.models import Q
        from game.models import DuelMatch, FavouriteArtist, GameScore, UserBest, UserElo

        # IsAuthenticated guarantees a real User here.
        user = cast(UserModel, request.user)

        game_scores = list(
            GameScore.objects.filter(user=user).values(
                'id', 'genre', 'artist_filter', 'difficulty',
                'songs_played', 'songs_correct', 'best_streak',
                'total_score', 'is_partial', 'played_at',
            )
        )

        favourite_artists = list(
            FavouriteArtist.objects.filter(user=user).values(
                'artist_name', 'created_at',
            )
        )

        duels = list(
            DuelMatch.objects.filter(Q(player1=user) | Q(player2=user)).values(
                'id', 'status', 'total_rounds', 'current_round',
                'player1_id', 'player2_id', 'player1_score', 'player2_score',
                'winner_id', 'created_at',
            )
        )

        elo = UserElo.objects.filter(user=user).values(
            'elo', 'wins', 'losses', 'draws', 'updated_at',
        ).first()

        best = UserBest.objects.filter(user=user).values(
            'best_score_overall', 'best_streak_overall',
            'total_songs_played', 'total_songs_correct', 'per_genre',
        ).first()

        payload = {
            'exported_at': timezone.now().isoformat(),
            'profile': {
                'id': str(user.id),
                'username': user.username,
                'email': user.email,
                'games_played': user.games_played,
                'games_won': user.games_won,
                'total_points': user.total_points,
                'perfect_games': user.perfect_games,
                'created_at': user.created_at.isoformat(),
            },
            'game_scores': [
                {**s, 'id': str(s['id']), 'played_at': s['played_at'].isoformat() if s['played_at'] else None}
                for s in game_scores
            ],
            'favourite_artists': [
                {**a, 'created_at': a['created_at'].isoformat() if a['created_at'] else None}
                for a in favourite_artists
            ],
            'duels': [
                {
                    **d,
                    'id': str(d['id']),
                    'player1_id': str(d['player1_id']),
                    'player2_id': str(d['player2_id']),
                    'winner_id': str(d['winner_id']) if d['winner_id'] else None,
                    'created_at': d['created_at'].isoformat() if d['created_at'] else None,
                }
                for d in duels
            ],
            'elo': (
                {**elo, 'updated_at': elo['updated_at'].isoformat() if elo['updated_at'] else None}
                if elo else None
            ),
            'personal_bests': best,
        }

        json_bytes = json.dumps(payload, indent=2, default=str).encode('utf-8')
        filename = f"songspot_data_{user.id}.json"

        response = HttpResponse(json_bytes, content_type='application/json')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response


class DeleteAccountView(APIView):
    """
    Permanently delete the current user's account and all associated data.

    DELETE /api/auth/account/
    Headers: Authorization: Bearer <access_token>
    Body: {
        "password": "secret"
    }
    """
    permission_classes = [IsAuthenticated]

    def delete(self, request: Request) -> Response:
        serializer = DeleteAccountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = request.user
        if not user.check_password(serializer.validated_data['password']):
            return error_response(
                code=ErrorCode.INVALID_PASSWORD,
                message='Invalid password.',
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            user.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)


class PasswordResetConfirmPageView(View):
    def _render_page(
        self,
        request: HttpRequest,
        *,
        uidb64: str,
        token: str,
        form: SetPasswordForm | None = None,
        success: bool = False,
    ) -> HttpResponse:
        lang = _normalize_locale(
            request.POST.get('lang')
            or request.GET.get('lang')
            or request.headers.get('Accept-Language')
        )
        copy = _password_reset_copy(lang)
        user = _get_user_from_uid(uidb64)
        validlink = bool(user and default_token_generator.check_token(user, token))

        if validlink and form is None and not success:
            with translation.override(lang):
                # validlink is only True when user is not None.
                form = _set_password_form(cast(UserModel, user), None, copy)

        return render(
            request,
            'site/password_reset_confirm.html',
            {
                'active_page': None,
                'lang': lang,
                'copy': copy,
                'form': form,
                'success': success,
                'validlink': validlink,
            },
        )

    def get(self, request: HttpRequest, uidb64: str, token: str) -> HttpResponse:
        return self._render_page(request, uidb64=uidb64, token=token)

    def post(self, request: HttpRequest, uidb64: str, token: str) -> HttpResponse:
        lang = _normalize_locale(
            request.POST.get('lang')
            or request.GET.get('lang')
            or request.headers.get('Accept-Language')
        )
        copy = _password_reset_copy(lang)
        user = _get_user_from_uid(uidb64)
        if not user or not default_token_generator.check_token(user, token):
            return self._render_page(request, uidb64=uidb64, token=token)

        with translation.override(lang):
            form = _set_password_form(user, request.POST, copy)
            is_valid = form.is_valid()
        if is_valid:
            with transaction.atomic():
                form.save()
                _blacklist_outstanding_tokens(user)
            return self._render_page(
                request,
                uidb64=uidb64,
                token=token,
                success=True,
            )

        return self._render_page(
            request,
            uidb64=uidb64,
            token=token,
            form=form,
        )
