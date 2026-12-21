from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from django.core.cache import cache
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.test.utils import override_settings
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.contrib.auth.tokens import default_token_generator
from rest_framework.test import APITestCase, APIClient
from rest_framework import status
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from .models import BugReport, User

if TYPE_CHECKING:
    from rest_framework.response import _MonkeyPatchedResponse


class UserModelTests(TestCase):
    """Tests for the custom User model."""

    def test_create_user(self) -> None:
        """Test creating a regular user."""
        user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.assertEqual(user.email, 'test@example.com')
        self.assertEqual(user.username, 'testuser')
        self.assertTrue(user.is_active)
        self.assertFalse(user.is_staff)
        self.assertTrue(user.check_password('testpass123'))

    def test_create_user_without_email_raises_error(self) -> None:
        """Test that creating a user without email raises an error."""
        with self.assertRaises(ValueError):
            User.objects.create_user(
                username='testuser',
                email='',
                password='testpass123'
            )

    def test_create_superuser(self) -> None:
        """Test creating a superuser."""
        admin = User.objects.create_superuser(
            username='admin',
            email='admin@example.com',
            password='adminpass123'
        )
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.is_superuser)

    def test_user_string_representation(self) -> None:
        """Test the string representation of a user."""
        user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.assertEqual(str(user), 'test@example.com')

    def test_create_user_normalizes_email_to_lowercase(self) -> None:
        user = User.objects.create_user(
            username='testuser',
            email='Test@Example.COM',
            password='testpass123',
        )
        self.assertEqual(user.email, 'test@example.com')


class RegisterViewTests(APITestCase):
    """Tests for user registration endpoint."""

    def setUp(self) -> None:
        cache.clear()
        self.register_url = '/api/auth/register/'

    def test_register_user_success(self) -> None:
        """Test successful user registration."""
        data = {
            'email': 'newuser@example.com',
            'username': 'newuser',
            'password': 'securepass123',
            'password_confirm': 'securepass123'
        }
        response = self.client.post(self.register_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn('user', response.data)
        self.assertIn('tokens', response.data)
        self.assertIn('access', response.data['tokens'])
        self.assertIn('refresh', response.data['tokens'])
        self.assertEqual(response.data['user']['email'], 'newuser@example.com')

    def test_register_user_password_mismatch(self) -> None:
        """Test registration fails when passwords don't match."""
        data = {
            'email': 'newuser@example.com',
            'username': 'newuser',
            'password': 'securepass123',
            'password_confirm': 'differentpass'
        }
        response = self.client.post(self.register_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_user_duplicate_email(self) -> None:
        """Test registration fails with duplicate email."""
        User.objects.create_user(
            username='existing',
            email='existing@example.com',
            password='testpass123'
        )
        data = {
            'email': 'existing@example.com',
            'username': 'newuser',
            'password': 'securepass123',
            'password_confirm': 'securepass123'
        }
        response = self.client.post(self.register_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_user_missing_fields(self) -> None:
        """Test registration fails with missing fields."""
        data = {
            'email': 'newuser@example.com'
        }
        response = self.client.post(self.register_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_user_lowercases_email(self) -> None:
        data = {
            'email': 'NewUser@Example.COM',
            'username': 'newuser',
            'password': 'securepass123',
            'password_confirm': 'securepass123'
        }
        response = self.client.post(self.register_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['user']['email'], 'newuser@example.com')


class LoginViewTests(APITestCase):
    """Tests for user login endpoint."""

    def setUp(self) -> None:
        cache.clear()
        self.login_url = '/api/auth/login/'
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )

    def test_login_success(self) -> None:
        """Test successful login."""
        data = {
            'email': 'test@example.com',
            'password': 'testpass123'
        }
        response = self.client.post(self.login_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('user', response.data)
        self.assertIn('tokens', response.data)
        self.assertIn('access', response.data['tokens'])
        self.assertIn('refresh', response.data['tokens'])

    def test_login_wrong_password(self) -> None:
        """Test login fails with wrong password."""
        data = {
            'email': 'test@example.com',
            'password': 'wrongpassword'
        }
        response = self.client.post(self.login_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_login_nonexistent_user(self) -> None:
        """Test login fails with nonexistent email."""
        data = {
            'email': 'nonexistent@example.com',
            'password': 'testpass123'
        }
        response = self.client.post(self.login_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_login_missing_fields(self) -> None:
        """Test login fails with missing fields."""
        data = {
            'email': 'test@example.com'
        }
        response = self.client.post(self.login_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_login_is_case_insensitive_for_email(self) -> None:
        data = {
            'email': 'Test@Example.COM',
            'password': 'testpass123'
        }
        response = self.client.post(self.login_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class LogoutViewTests(APITestCase):
    """Tests for user logout endpoint."""

    def setUp(self) -> None:
        cache.clear()
        self.logout_url = '/api/auth/logout/'
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.refresh = RefreshToken.for_user(self.user)
        self.access_token = str(self.refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access_token}')

    def test_logout_success(self) -> None:
        """Test successful logout."""
        data = {
            'refresh': str(self.refresh)
        }
        response = self.client.post(self.logout_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_logout_without_refresh_token(self) -> None:
        """Test logout fails without refresh token."""
        response = self.client.post(self.logout_url, {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_logout_unauthenticated(self) -> None:
        """Test logout fails without authentication."""
        self.client.credentials()  # Remove auth
        data = {
            'refresh': str(self.refresh)
        }
        response = self.client.post(self.logout_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class RefreshTokenViewTests(APITestCase):
    """Tests for token refresh endpoint."""

    def setUp(self) -> None:
        cache.clear()
        self.refresh_url = '/api/auth/token/refresh/'
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.refresh = RefreshToken.for_user(self.user)

    def test_refresh_token_success(self) -> None:
        """Test successful token refresh."""
        data = {
            'refresh': str(self.refresh)
        }
        response = self.client.post(self.refresh_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('access', response.data)
        self.assertIn('refresh', response.data)

    def _refresh_with(self, token: str) -> Any:
        return self.client.post(self.refresh_url, {'refresh': token}, format='json')

    def test_refresh_rotates_and_blacklists_the_old_token(self) -> None:
        response = self._refresh_with(str(self.refresh))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotEqual(response.data['refresh'], str(self.refresh))
        self.assertTrue(BlacklistedToken.objects.filter(token__jti=self.refresh['jti']).exists())
        # The new one works in turn.
        self.assertEqual(self._refresh_with(response.data['refresh']).status_code, status.HTTP_200_OK)

    def test_a_just_replaced_token_is_honoured_briefly(self) -> None:
        # A lost response or an older app racing two refreshes: the phone
        # presents the token the server has just replaced.
        self._refresh_with(str(self.refresh))
        response = self._refresh_with(str(self.refresh))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('refresh', response.data)

    def test_a_replaced_token_is_refused_after_the_grace_window(self) -> None:
        from datetime import timedelta
        from django.utils import timezone
        from authentication.views import REFRESH_REUSE_GRACE
        self._refresh_with(str(self.refresh))
        later = timezone.now() + REFRESH_REUSE_GRACE + timedelta(seconds=1)
        with patch('django.core.cache.backends.locmem.time.time', return_value=later.timestamp()):
            response = self._refresh_with(str(self.refresh))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_a_logged_out_token_gets_no_grace(self) -> None:
        access = str(self.refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        self.client.post('/api/auth/logout/', {'refresh': str(self.refresh)}, format='json')
        self.client.credentials()
        self.assertEqual(
            self._refresh_with(str(self.refresh)).status_code, status.HTTP_401_UNAUTHORIZED,
        )

    def test_a_tampered_token_is_refused_even_inside_the_window(self) -> None:
        self._refresh_with(str(self.refresh))
        head, payload, signature = str(self.refresh).split('.')
        forged = f'{head}.{payload}.{signature[:-4]}AAAA'
        self.assertEqual(self._refresh_with(forged).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_a_deactivated_player_cannot_refresh(self) -> None:
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        response = self._refresh_with(str(self.refresh))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_refresh_records_activity_at_most_hourly(self) -> None:
        from datetime import timedelta
        from django.utils import timezone
        self.assertIsNone(self.user.last_login)

        token = self._refresh_with(str(self.refresh)).data['refresh']
        self.user.refresh_from_db()
        first = self.user.last_login
        self.assertIsNotNone(first)

        # A second refresh within the hour does not write again.
        token = self._refresh_with(token).data['refresh']
        self.user.refresh_from_db()
        self.assertEqual(self.user.last_login, first)

        # An older one is brought forward.
        stale = timezone.now() - timedelta(hours=2)
        User.objects.filter(pk=self.user.pk).update(last_login=stale)
        self._refresh_with(token)
        self.user.refresh_from_db()
        self.assertGreater(self.user.last_login, stale)

    def test_refresh_token_missing(self) -> None:
        """Test refresh fails without token."""
        response = self.client.post(self.refresh_url, {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_refresh_with_a_malformed_body_is_a_bad_request(self) -> None:
        for body in ([str(self.refresh)], 'refresh', {'refresh': 123}, {'refresh': [str(self.refresh)]}):
            with self.subTest(body=body):
                response = self.client.post(self.refresh_url, body, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_refresh_token_invalid(self) -> None:
        """Test refresh fails with invalid token."""
        data = {
            'refresh': 'invalid-token'
        }
        response = self.client.post(self.refresh_url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='no-reply@songspot.test',
)
class PasswordResetFlowTests(APITestCase):
    def setUp(self) -> None:
        cache.clear()
        self.request_url = '/api/auth/password-reset/request/'
        self.user = User.objects.create_user(
            username='reset-user',
            email='reset@example.com',
            password='oldpass123A',
        )

    def test_password_reset_request_sends_email_and_includes_lang(self) -> None:
        response = self.client.post(
            self.request_url,
            {'email': 'Reset@Example.com', 'locale': 'fr'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('/reset-password/', mail.outbox[0].body)
        self.assertIn('lang=fr', mail.outbox[0].body)

    def test_password_reset_request_retries_a_dropped_smtp_connection(self) -> None:
        import smtplib
        from django.core.mail import EmailMessage
        real_send = EmailMessage.send
        calls = []

        def flaky_send(message: EmailMessage, *args: Any, **kwargs: Any) -> int:
            calls.append(1)
            if len(calls) == 1:
                raise smtplib.SMTPServerDisconnected('Connection unexpectedly closed')
            return real_send(message, *args, **kwargs)

        with patch('authentication.views.time.sleep'), \
                patch('authentication.views.EmailMessage.send', autospec=True, side_effect=flaky_send):
            response = self.client.post(self.request_url, {'email': 'reset@example.com'}, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(mail.outbox), 1)

    def test_password_reset_request_is_silent_for_unknown_email(self) -> None:
        response = self.client.post(
            self.request_url,
            {'email': 'missing@example.com'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 0)

    def test_password_reset_request_enforces_email_cooldown(self) -> None:
        first = self.client.post(
            self.request_url,
            {'email': 'reset@example.com'},
            format='json',
        )
        second = self.client.post(
            self.request_url,
            {'email': 'Reset@Example.com'},
            format='json',
        )

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)

    def test_password_reset_request_ip_throttle_blocks_after_three_attempts(self) -> None:
        responses = []
        for email in (
            'one@example.com',
            'two@example.com',
            'three@example.com',
            'four@example.com',
        ):
            responses.append(
                self.client.post(
                    self.request_url,
                    {'email': email},
                    format='json',
                )
            )

        self.assertEqual(responses[0].status_code, status.HTTP_200_OK)
        self.assertEqual(responses[1].status_code, status.HTTP_200_OK)
        self.assertEqual(responses[2].status_code, status.HTTP_200_OK)
        self.assertEqual(responses[3].status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_password_reset_confirm_updates_password_and_blacklists_tokens(self) -> None:
        refresh = RefreshToken.for_user(self.user)
        reset_url = reverse(
            'password_reset_confirm',
            kwargs={
                'uidb64': urlsafe_base64_encode(force_bytes(self.user.pk)),
                'token': default_token_generator.make_token(self.user),
            },
        )
        response = self.client.post(
            f'{reset_url}?lang=en',
            {
                'lang': 'en',
                'new_password1': 'BrandNewPass123',
                'new_password2': 'BrandNewPass123',
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('BrandNewPass123'))
        self.assertTrue(
            BlacklistedToken.objects.filter(token__user=self.user).exists()
        )


@override_settings(BUG_REPORT_EMAIL='dev@example.com')
class BugReportViewTests(APITestCase):
    url = '/api/auth/bug-report/'

    def setUp(self) -> None:
        cache.clear()
        self.user = User.objects.create_user(
            username='reporter',
            email='reporter@example.com',
            password='testpass123',
        )

    def _report(self, **overrides: Any) -> '_MonkeyPatchedResponse':
        body = {
            'message': 'The song never started after I picked Rock.',
            'app_version': '2.3.1 (50)',
            'platform': 'android',
            'locale': 'fr',
        }
        body.update(overrides)
        return self.client.post(self.url, body, format='json')

    def test_a_report_is_emailed_to_the_developer(self) -> None:
        self.client.force_authenticate(self.user)
        response = self._report()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ['dev@example.com'])
        self.assertEqual(email.reply_to, ['reporter@example.com'])
        self.assertIn('reporter', email.subject)
        self.assertIn('The song never started after I picked Rock.', email.body)
        self.assertIn('2.3.1 (50)', email.body)
        self.assertTrue(BugReport.objects.get().emailed)

    def test_a_guest_can_report_too(self) -> None:
        response = self._report()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIsNone(BugReport.objects.get().user)
        self.assertEqual(mail.outbox[0].reply_to, [])

    def test_a_report_is_kept_when_the_email_fails(self) -> None:
        with patch('authentication.views.EmailMessage.send', side_effect=OSError('smtp down')):
            response = self._report()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(BugReport.objects.get().emailed)

    def test_a_report_too_short_to_describe_anything_is_refused(self) -> None:
        response = self._report(message='   bug   ')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(BugReport.objects.exists())

    def test_reports_are_limited_per_account(self) -> None:
        self.client.force_authenticate(self.user)
        codes = [self._report().status_code for _ in range(6)]
        self.assertEqual(codes[:5], [status.HTTP_201_CREATED] * 5)
        self.assertEqual(codes[5], status.HTTP_429_TOO_MANY_REQUESTS)


class UserProfileViewTests(APITestCase):
    """Tests for user profile endpoint."""

    def setUp(self) -> None:
        cache.clear()
        self.profile_url = '/api/auth/profile/'
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.refresh = RefreshToken.for_user(self.user)
        self.access_token = str(self.refresh.access_token)

    def test_get_profile_authenticated(self) -> None:
        """Test getting profile when authenticated."""
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access_token}')
        response = self.client.get(self.profile_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['email'], 'test@example.com')
        self.assertEqual(response.data['username'], 'testuser')

    def test_get_profile_unauthenticated(self) -> None:
        """Test getting profile fails when not authenticated."""
        response = self.client.get(self.profile_url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class DeleteAccountViewTests(APITestCase):
    """Tests for the account deletion endpoint."""

    def setUp(self) -> None:
        cache.clear()
        self.delete_url = '/api/auth/account/'
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.refresh = RefreshToken.for_user(self.user)
        self.access_token = str(self.refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access_token}')

    def test_delete_account_success(self) -> None:
        """Test the password sent in the DELETE body is read and the user removed."""
        response = self.client.delete(
            self.delete_url, {'password': 'testpass123'}, format='json'
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())

    def test_delete_account_wrong_password(self) -> None:
        """Test deletion fails with a wrong password and keeps the user."""
        response = self.client.delete(
            self.delete_url, {'password': 'wrongpass'}, format='json'
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_delete_account_without_password(self) -> None:
        """Test deletion fails when no password is sent at all."""
        response = self.client.delete(self.delete_url, {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_delete_account_unauthenticated(self) -> None:
        """Test deletion fails without authentication."""
        self.client.credentials()
        response = self.client.delete(
            self.delete_url, {'password': 'testpass123'}, format='json'
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class ChangeEmailViewTests(APITestCase):
    """Tests for the email change endpoint."""

    def setUp(self) -> None:
        cache.clear()
        self.change_email_url = reverse('authentication:change_email')
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.refresh = RefreshToken.for_user(self.user)
        self.access_token = str(self.refresh.access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access_token}')

    def test_change_email_success(self) -> None:
        """Test the password sent in the body is read and the email updated."""
        response = self.client.post(self.change_email_url, {
            'current_password': 'testpass123',
            'new_email': 'new@example.com',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'new@example.com')

    def test_change_email_wrong_password(self) -> None:
        """Test the change fails with a wrong password and keeps the old email."""
        response = self.client.post(self.change_email_url, {
            'current_password': 'wrongpass',
            'new_email': 'new@example.com',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'test@example.com')

    def test_change_email_without_password(self) -> None:
        """Test the change fails when no password is sent at all."""
        response = self.client.post(self.change_email_url, {
            'new_email': 'new@example.com',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'test@example.com')

    def test_change_email_already_taken(self) -> None:
        """Test the change fails when another account already uses that email."""
        User.objects.create_user(
            username='other', email='taken@example.com', password='otherpass123'
        )
        response = self.client.post(self.change_email_url, {
            'current_password': 'testpass123',
            'new_email': 'taken@example.com',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'test@example.com')

    def test_change_email_unauthenticated(self) -> None:
        """Test the change fails without authentication."""
        self.client.credentials()
        response = self.client.post(self.change_email_url, {
            'current_password': 'testpass123',
            'new_email': 'new@example.com',
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
