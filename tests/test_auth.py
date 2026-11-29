"""Tests for local account handling and remember-me selection."""

from spotifyProject import auth


class TestPasswordHashing:
    def test_round_trip(self):
        stored = auth._hash_password("s3cret-pw")
        assert auth._verify_password("s3cret-pw", stored) is True

    def test_wrong_password_rejected(self):
        stored = auth._hash_password("s3cret-pw")
        assert auth._verify_password("wrong", stored) is False

    def test_hash_is_salted(self):
        assert auth._hash_password("same") != auth._hash_password("same")

    def test_hash_never_contains_plaintext(self):
        assert "hunter2" not in auth._hash_password("hunter2")

    def test_malformed_hash_is_rejected(self):
        for bad in ["", "not-a-hash", "pbkdf2_sha256$bad", "pbkdf2_sha256$1$zz$zz"]:
            assert auth._verify_password("x", bad) is False

    def test_unknown_algorithm_is_rejected(self):
        stored = auth._hash_password("pw").replace("pbkdf2_sha256", "pbkdf2_nope")
        assert auth._verify_password("pw", stored) is False

    def test_excessive_iterations_rejected(self):
        stored = auth._hash_password("pw")
        parts = stored.split("$")
        parts[1] = "999999999"
        assert auth._verify_password("pw", "$".join(parts)) is False


class TestAccounts:
    def test_register_and_login(self, user_data_dir):
        ok, _ = auth.register_user("alice", "pw")
        assert ok
        assert auth.login_user("alice", "pw") == (True, "Login successful.")
        assert auth.login_user("alice", "nope") == (False, "Incorrect password.")
        assert auth.login_user("bob", "pw")[0] is False

    def test_case_insensitive_username_round_trip(self, user_data_dir):
        ok, _ = auth.register_user("Alice", "pw")
        assert ok is True
        assert auth.login_user("Alice", "pw") == (True, "Login successful.")
        assert auth.login_user("ALICE", "pw") == (True, "Login successful.")
        assert auth.login_user("  alice  ", "pw") == (True, "Login successful.")
        assert auth.register_user("ALICE", "other")[0] is False

    def test_legacy_mixed_case_key_still_works(self, user_data_dir):
        pw_hash = auth._hash_password("secret")
        auth.save_users({"LegacyUser": {"password_hash": pw_hash, "remember_me": False}})
        assert auth.login_user("LegacyUser", "secret")[0] is True
        assert auth.login_user("legacyuser", "secret")[0] is True

    def test_duplicate_username_rejected(self, user_data_dir):
        assert auth.register_user("alice", "pw")[0] is True
        ok, message = auth.register_user("alice", "other")
        assert ok is False
        assert "exists" in message

    def test_blank_username_or_password_rejected(self, user_data_dir):
        assert auth.register_user("   ", "pw")[0] is False
        assert auth.register_user("alice", "")[0] is False

    def test_corrupt_or_non_dict_json_backed_up(self, user_data_dir):
        data_file = user_data_dir / "user_data.json"
        data_file.write_text("[1, 2, 3]", encoding="utf-8")
        assert auth.load_users() == {}
        assert (user_data_dir / "user_data.json.bak").exists()

    def test_playlist_and_spotify_id_round_trip(self, user_data_dir):
        auth.register_user("alice", "pw")
        uri = "spotify:playlist:0ZyG7KYBa5cT8oJua0V4jJ"
        assert auth.set_user_playlist("Alice", uri) is True
        assert auth.get_user_playlist("ALICE") == uri
        assert auth.set_user_spotify_id("Alice", "sp_alice_123") is True
        assert auth.get_user_spotify_id("alice") == "sp_alice_123"

    def test_playlist_for_unknown_user(self, user_data_dir):
        assert auth.get_user_playlist("ghost") is None
        assert auth.set_user_playlist("ghost", "spotify:playlist:x") is False


class TestRememberMe:
    def test_no_remembered_user_by_default(self, user_data_dir):
        auth.register_user("alice", "pw")
        assert auth.get_remembered_user() is None

    def test_remembered_user_is_returned(self, user_data_dir):
        auth.register_user("alice", "pw")
        auth.set_remember_me("alice", True)
        assert auth.get_remembered_user() == "alice"

    def test_most_recent_login_wins(self, user_data_dir):
        """Regression: the first remembered account used to win regardless."""
        for name in ("alice", "bob"):
            auth.register_user(name, "pw")
        auth.set_remember_me("alice", True)
        auth.set_remember_me("bob", True)
        assert auth.get_remembered_user() == "bob"

        auth.set_remember_me("alice", True)
        assert auth.get_remembered_user() == "alice"

    def test_clearing_remember_me(self, user_data_dir):
        auth.register_user("alice", "pw")
        auth.set_remember_me("alice", True)
        auth.clear_remember_me("alice")
        assert auth.get_remembered_user() is None

    def test_legacy_last_logged_in_value_is_tolerated(self, user_data_dir):
        auth.register_user("alice", "pw")
        users = auth.load_users()
        users["alice"]["remember_me"] = True
        users["alice"]["last_logged_in"] = "alice"
        auth.save_users(users)
        assert auth.get_remembered_user() == "alice"
