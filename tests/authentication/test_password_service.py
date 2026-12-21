"""Tests for PasswordService — add password and change password."""

from unittest.mock import patch

import pytest

from core.authentication.password_service import PasswordService
from core.authentication.validators import AuthenticationError


@pytest.fixture
def email_user(create_user):
    """User who signed up with email+password."""
    return create_user(
        email="email@test.com",
        username="emailuser",
        password="OldPass123!",
    )


@pytest.fixture
def oauth_user(db):
    """User who signed up via Google OAuth (no usable password)."""
    from core.users.models import User

    user = User.objects.create(
        email="oauth@test.com",
        username="oauthuser",
        auth_provider="google",
        is_email_verified=True,
    )
    user.set_unusable_password()
    user.save()
    return user


class TestAddPassword:
    """Tests for PasswordService.add_password."""

    @pytest.fixture(autouse=True)
    def _legacy_policy(self, settings):
        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = False

    @patch("core.shared.tasks.email_tasks.queue_email_delivery")
    def test_first_password_verifies_and_consumes_code(self, mock_queue, oauth_user, settings):
        from django_redis import get_redis_connection

        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True
        uid = str(oauth_user.id)
        password = "FirstPass123!"  # pragma: allowlist secret
        PasswordService.request_password_change_otp(uid)
        otp = get_redis_connection("default").get(f"otp:password_change:{uid}").decode()
        wrong = "1" + otp[1:] if otp.startswith("0") else "0" + otp[1:]
        for code, expected in [(None, "OTP_REQUIRED"), (wrong, "INVALID_OTP")]:
            with pytest.raises(AuthenticationError) as exc:
                PasswordService.add_password(uid, password, otp_code=code)
            assert exc.value.code == expected
            oauth_user.refresh_from_db()
            assert not oauth_user.has_usable_password()

        with patch("core.authentication.tokens.TokenService.revoke_all_user_tokens") as revoke:
            PasswordService.add_password(uid, password, otp_code=otp)
            revoke.assert_called_once_with(uid)

        with pytest.raises(AuthenticationError) as exc:
            PasswordService.change_password(uid, password, "OtherPass456!", otp_code=otp)
        assert exc.value.code == "OTP_EXPIRED"
        oauth_user.refresh_from_db()
        assert oauth_user.check_password(password)

    def test_oauth_user_can_add_password(self, oauth_user):
        result = PasswordService.add_password(str(oauth_user.id), "NewPass123!")
        assert "user" in result

        oauth_user.refresh_from_db()
        assert oauth_user.has_usable_password() is True

    def test_user_with_password_cannot_add_again(self, email_user):
        with pytest.raises(AuthenticationError) as exc_info:
            PasswordService.add_password(str(email_user.id), "Another123!")
        assert exc_info.value.code == "PASSWORD_ALREADY_EXISTS"

    def test_weak_password_fails(self, oauth_user):
        with pytest.raises(AuthenticationError) as exc_info:
            PasswordService.add_password(str(oauth_user.id), "short")
        assert exc_info.value.code == "PASSWORD_LENGTH_INVALID"

    def test_can_login_with_added_password(self, oauth_user):
        """After adding password, user can authenticate with it."""
        PasswordService.add_password(str(oauth_user.id), "MyNewPass123!")

        oauth_user.refresh_from_db()
        assert oauth_user.check_password("MyNewPass123!") is True

    def test_has_usable_password_true_after(self, oauth_user):
        assert oauth_user.has_usable_password() is False
        PasswordService.add_password(str(oauth_user.id), "Secure123!")
        oauth_user.refresh_from_db()
        assert oauth_user.has_usable_password() is True


class TestChangePassword:
    """Tests for PasswordService.change_password."""

    @pytest.fixture(autouse=True)
    def _default_no_otp(self, settings):
        # Existing cases assume the OTP step is off; individual tests that need
        # it opt in by setting the flag True.
        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = False

    def test_change_password_success(self, email_user):
        result = PasswordService.change_password(
            user_id=str(email_user.id),
            current_password="OldPass123!",
            new_password="NewPass456!",
        )
        assert result["message"] == "Password changed successfully."
        assert result["signed_out_devices"] == 0

        email_user.refresh_from_db()
        assert email_user.check_password("NewPass456!") is True

    def test_oauth_user_can_set_first_password_without_current(self, oauth_user):
        """Google/OAuth users (no password) can set a first password without a
        current password."""
        result = PasswordService.change_password(
            user_id=str(oauth_user.id),
            current_password="",
            new_password="FirstPass123!",
        )
        assert result["message"] == "Password changed successfully."
        oauth_user.refresh_from_db()
        assert oauth_user.check_password("FirstPass123!") is True

    def test_oauth_user_change_requires_otp_when_flag_enabled(self, settings, oauth_user):
        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True
        with pytest.raises(AuthenticationError) as exc_info:
            PasswordService.change_password(
                user_id=str(oauth_user.id),
                current_password="",
                new_password="FirstPass123!",
            )
        assert exc_info.value.code == "OTP_REQUIRED"

    def test_optional_otp_is_ignored_when_flag_disabled(self, settings, email_user):
        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = False

        result = PasswordService.change_password(
            user_id=str(email_user.id),
            current_password="OldPass123!",
            new_password="NewPass456!",
            otp_code="000000",
        )

        assert result["message"] == "Password changed successfully."
        email_user.refresh_from_db()
        assert email_user.check_password("NewPass456!") is True

    def test_missing_current_password_preserves_otp(self, settings, email_user):
        from django_redis import get_redis_connection

        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True
        redis = get_redis_connection("default")
        key = f"otp:password_change:{email_user.id}"
        redis.setex(key, 60, "123456")
        with pytest.raises(AuthenticationError) as exc:
            PasswordService.change_password(
                str(email_user.id), "", "NewPass456!", otp_code="123456"
            )
        assert exc.value.code == "CURRENT_PASSWORD_INCORRECT"
        assert redis.get(key) == b"123456"

    def test_replaced_code_is_preserved_during_verification(self, settings, email_user):
        from django_redis import get_redis_connection

        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True
        redis = get_redis_connection("default")
        key = f"otp:password_change:{email_user.id}"
        redis.setex(key, 60, "123456")
        original_get = redis.get

        def replace_after_read(name):
            value = original_get(name)
            if name == key:
                redis.setex(key, 60, "654321")
            return value

        with patch("django_redis.get_redis_connection", return_value=redis), patch.object(
            redis, "get", side_effect=replace_after_read
        ), pytest.raises(AuthenticationError) as exc:
            PasswordService.change_password(
                str(email_user.id), "OldPass123!", "NewPass456!", otp_code="123456"
            )
        assert exc.value.code == "OTP_EXPIRED"
        assert redis.get(key) == b"654321"
        email_user.refresh_from_db()
        assert email_user.check_password("OldPass123!")

    def test_wrong_current_password_fails(self, email_user):
        with pytest.raises(AuthenticationError) as exc_info:
            PasswordService.change_password(
                user_id=str(email_user.id),
                current_password="WrongPass!",
                new_password="NewPass456!",
            )
        assert exc_info.value.code == "CURRENT_PASSWORD_INCORRECT"

    def test_weak_new_password_fails(self, email_user):
        with pytest.raises(AuthenticationError) as exc_info:
            PasswordService.change_password(
                user_id=str(email_user.id),
                current_password="OldPass123!",
                new_password="weak",
            )
        assert exc_info.value.code == "PASSWORD_LENGTH_INVALID"

    @patch("core.authentication.password_service.TokenService")
    def test_sign_out_other_devices(self, mock_token_service, email_user):
        """Password changes revoke every pre-change session."""
        mock_token_service.revoke_all_user_tokens.return_value = 3

        result = PasswordService.change_password(
            user_id=str(email_user.id),
            current_password="OldPass123!",
            new_password="NewPass456!",
            sign_out_other_devices=True,
            current_jti="keep-this-jti",
        )
        assert result["signed_out_devices"] == 3
        mock_token_service.revoke_all_user_tokens.assert_called_once_with(str(email_user.id))

    @patch("core.authentication.password_service.TokenService")
    def test_signout_false_still_revokes_sessions(self, mock_token_service, email_user):
        """The compatibility flag cannot weaken password-change security."""
        mock_token_service.revoke_all_user_tokens.return_value = 2
        result = PasswordService.change_password(
            user_id=str(email_user.id),
            current_password="OldPass123!",
            new_password="NewPass456!",
            sign_out_other_devices=False,
        )
        assert result["signed_out_devices"] == 2
        mock_token_service.revoke_all_user_tokens.assert_called_once_with(str(email_user.id))

    @patch("core.authentication.password_service.log_security_event")
    def test_password_change_logs_event(self, mock_log, email_user):
        """Password change logs a security event."""
        PasswordService.change_password(
            user_id=str(email_user.id),
            current_password="OldPass123!",
            new_password="NewPass456!",
        )
        mock_log.assert_called_once()
        assert mock_log.call_args[0][0] == "auth.password_changed_sessions_revoked"

    @patch("core.shared.tasks.email_tasks.queue_email_delivery")
    def test_request_password_change_otp_sends_authenticated_code(self, mock_queue, email_user):
        result = PasswordService.request_password_change_otp(str(email_user.id))

        assert result["purpose"] == "password_change"
        assert result["expires_in"] == 600
        assert result["resend_after"] == 30
        mock_queue.assert_called_once()
        assert mock_queue.call_args.kwargs["email_kind"] == "otp_password_change"

    def test_password_change_requires_otp_when_flag_enabled(self, settings, email_user):
        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True

        with pytest.raises(AuthenticationError) as exc_info:
            PasswordService.change_password(
                user_id=str(email_user.id),
                current_password="OldPass123!",
                new_password="NewPass456!",
            )

        assert exc_info.value.code == "OTP_REQUIRED"

    @patch("core.shared.tasks.email_tasks.queue_email_delivery")
    def test_password_change_consumes_valid_otp_when_flag_enabled(
        self, mock_queue, settings, email_user
    ):
        from django_redis import get_redis_connection

        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True
        PasswordService.request_password_change_otp(str(email_user.id))
        redis_conn = get_redis_connection("default")
        otp = redis_conn.get(f"otp:password_change:{email_user.id}").decode()

        result = PasswordService.change_password(
            user_id=str(email_user.id),
            current_password="OldPass123!",
            new_password="NewPass456!",
            otp_code=otp,
        )

        assert result["message"] == "Password changed successfully."
        assert redis_conn.get(f"otp:password_change:{email_user.id}") is None
        email_user.refresh_from_db()
        assert email_user.check_password("NewPass456!") is True

    @patch("core.shared.tasks.email_tasks.queue_email_delivery")
    def test_weak_password_does_not_consume_password_change_otp(
        self, mock_queue, settings, email_user
    ):
        from django_redis import get_redis_connection

        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True
        PasswordService.request_password_change_otp(str(email_user.id))
        redis_conn = get_redis_connection("default")
        redis_key = f"otp:password_change:{email_user.id}"
        otp = redis_conn.get(redis_key).decode()

        with pytest.raises(AuthenticationError) as exc_info:
            PasswordService.change_password(
                user_id=str(email_user.id),
                current_password="OldPass123!",
                new_password="weak",
                otp_code=otp,
            )

        assert exc_info.value.code == "PASSWORD_LENGTH_INVALID"
        assert redis_conn.get(redis_key).decode() == otp

    @patch("core.shared.tasks.email_tasks.queue_email_delivery")
    def test_wrong_current_password_fails_even_with_valid_otp(
        self, mock_queue, settings, email_user
    ):
        from django_redis import get_redis_connection

        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True
        PasswordService.request_password_change_otp(str(email_user.id))
        otp = get_redis_connection("default").get(f"otp:password_change:{email_user.id}").decode()

        with pytest.raises(AuthenticationError) as exc_info:
            PasswordService.change_password(
                user_id=str(email_user.id),
                current_password="WrongPass!",
                new_password="NewPass456!",
                otp_code=otp,
            )

        assert exc_info.value.code == "CURRENT_PASSWORD_INCORRECT"

    def test_password_change_rejects_invalid_otp_when_flag_enabled(self, settings, email_user):
        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True

        with pytest.raises(AuthenticationError) as exc_info:
            PasswordService.change_password(
                user_id=str(email_user.id),
                current_password="OldPass123!",
                new_password="NewPass456!",
                otp_code="000000",
            )

        assert exc_info.value.code == "OTP_EXPIRED"


class TestOAuthToPasswordFlow:
    """Integration test: OAuth user adds password then uses it."""

    @pytest.fixture(autouse=True)
    def _default_no_otp(self, settings):
        settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = False

    def test_full_flow(self, oauth_user):
        assert oauth_user.has_usable_password() is False

        PasswordService.add_password(str(oauth_user.id), "FirstPass123!")
        oauth_user.refresh_from_db()
        assert oauth_user.has_usable_password() is True
        assert oauth_user.check_password("FirstPass123!") is True

        result = PasswordService.change_password(
            user_id=str(oauth_user.id),
            current_password="FirstPass123!",
            new_password="SecondPass456!",
        )
        assert result["message"] == "Password changed successfully."

        oauth_user.refresh_from_db()
        assert oauth_user.check_password("SecondPass456!") is True
        assert oauth_user.check_password("FirstPass123!") is False


class TestPasswordResetRequest:
    """Tests for password reset OTP request behavior."""

    def test_existing_user_fails_when_reset_email_cannot_queue(self, email_user):
        with (
            patch("core.emails.services.EmailService.send_reset_password", return_value=False),
            pytest.raises(AuthenticationError) as exc_info,
        ):
            PasswordService.request_password_reset("email@test.com")

        assert exc_info.value.code == "OTP_EMAIL_QUEUE_FAILED"

    def test_unknown_user_still_returns_success_to_prevent_enumeration(self, db):
        with patch("core.emails.services.EmailService.send_reset_password") as mock_send:
            result = PasswordService.request_password_reset("missing@test.com")

        assert result is True
        mock_send.assert_not_called()


@pytest.mark.parametrize("operation", ["add", "change"])
@pytest.mark.parametrize(
    ("candidate", "error"),
    [
        ("a" * 5 + "1!", "PASSWORD_LENGTH_INVALID"),
        ("a" * 6 + "1!", None),
        ("a" * 18 + "1!", None),
        ("a" * 19 + "1!", "PASSWORD_LENGTH_INVALID"),
        ("1" * 7 + "!", "PASSWORD_NO_LETTER"),
        ("a" * 7 + "!", "PASSWORD_NO_NUMBER"),
        ("a" * 7 + "1", "PASSWORD_NO_SPECIAL"),
    ],
)
def test_password_policy_boundaries(operation, candidate, error, oauth_user, email_user, settings):
    from django_redis import get_redis_connection

    settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True
    user = oauth_user if operation == "add" else email_user
    uid = str(user.id)
    original_hash = user.password
    redis = get_redis_connection("default")
    key = f"otp:password_change:{uid}"
    code = "012345"
    redis.setex(key, 600, code)

    def submit():
        if operation == "add":
            return PasswordService.add_password(uid, candidate, otp_code=code)
        return PasswordService.change_password(uid, "OldPass123!", candidate, otp_code=code)

    with patch("core.authentication.tokens.TokenService.revoke_all_user_tokens") as revoke:
        if error:
            with pytest.raises(AuthenticationError) as exc:
                submit()
            assert exc.value.code == error
            user.refresh_from_db()
            assert user.password == original_hash
            assert redis.get(key) == code.encode()
            revoke.assert_not_called()
        else:
            submit()
            user.refresh_from_db()
            assert user.check_password(candidate)
            assert redis.get(key) is None
            revoke.assert_called_once_with(uid)


@pytest.mark.parametrize("attempts", [4, 5, 6])
def test_password_otp_attempt_limit(attempts, settings, oauth_user):
    from django_redis import get_redis_connection

    settings.AUTH_CHANGE_PASSWORD_REQUIRES_OTP = True
    redis = get_redis_connection("default")
    uid = str(oauth_user.id)
    key = f"otp:password_change:{uid}"
    redis.setex(key, 600, "012345")
    redis.setex(f"otp_attempts:password_change:{oauth_user.email}", 600, str(attempts))
    if attempts < 5:
        PasswordService.add_password(uid, "FirstPass123!", otp_code="012345")
        assert redis.get(key) is None
    else:
        with pytest.raises(AuthenticationError) as exc:
            PasswordService.add_password(uid, "FirstPass123!", otp_code="012345")
        assert exc.value.code == "MAX_ATTEMPTS_REACHED"
        oauth_user.refresh_from_db()
        assert not oauth_user.has_usable_password()
        assert redis.get(key) == b"012345"
