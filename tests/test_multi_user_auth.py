import unittest
from unittest.mock import patch

from fakes import JPEG, PNG, AppTestCase, enc_blob, enc_note, main
from auth import hash_password, verify_password


class AuthTests(AppTestCase):
    def test_hash_and_verify_password(self):
        hashed = hash_password("very-strong-password")
        self.assertNotEqual(hashed, "very-strong-password")
        self.assertTrue(verify_password("very-strong-password", hashed))
        self.assertFalse(verify_password("wrong-password", hashed))

    def test_register_logout_login_flow(self):
        with self.client() as client:
            self.assertEqual(self.register(client).status_code, 200)
            me = client.get("/auth/me")
            self.assertEqual(me.status_code, 200)
            self.assertEqual(me.json()["user"]["username"], "alice")
            self.assertEqual(client.post("/auth/logout").status_code, 200)
            self.assertEqual(client.get("/auth/me").status_code, 401)

            bad = client.post("/auth/login", data={"username": "alice", "password": "bad-pass-x"})
            self.assertEqual(bad.status_code, 401)
            good = client.post("/auth/login", data={"username": "alice", "password": "strong-password"})
            self.assertEqual(good.status_code, 200)
            self.assertFalse(good.json()["user"]["is_admin"])
            self.assertEqual(client.get("/auth/me").status_code, 200)

    def test_login_checks_password_even_for_unknown_user(self):
        with patch.object(main, "verify_password", wraps=main.verify_password) as spy:
            with self.client() as client:
                res = client.post("/auth/login", data={"username": "ghost", "password": "whatever-pass"})
            self.assertEqual(res.status_code, 401)
            spy.assert_called_once()

    def test_duplicate_username_is_409(self):
        with self.client() as client:
            self.assertEqual(self.register(client).status_code, 200)
        with self.client() as client:
            self.assertEqual(self.register(client).status_code, 409)

    def test_ntfy_is_gone(self):
        with self.client() as client:
            # a stale client still sending the old field must not break registration
            self.assertEqual(self.register(client, ntfy_topic="https://ntfy.sh/x").status_code, 200)
        self.assertNotIn("ntfy_topic", self.store.users[1])


BIN = "application/octet-stream"


class CheckinTests(AppTestCase):
    def test_checkin_ownership_isolation(self):
        with self.client() as a:
            self.register(a, "alice")
            self.assertEqual(a.post("/checkin", data={"note": enc_note("alice note"), "category": "journal"}).status_code, 200)
            history = a.get("/history?category=journal").json()
            self.assertEqual(len(history), 1)
            checkin_id = history[0]["id"]

        with self.client() as b:
            self.register(b, "bob")
            self.assertEqual(b.get("/history?category=journal").json(), [])
            self.assertEqual(b.delete(f"/checkin/{checkin_id}").status_code, 404)
            res = b.put(f"/checkin/{checkin_id}", data={"note": enc_note("intrusion"), "category": "journal"})
            self.assertEqual(res.status_code, 404)

    def test_plaintext_notes_are_refused(self):
        """The server only accepts ciphertext, so an out-of-date page can't quietly save readable text."""
        with self.client() as client:
            self.register(client)
            for note in ("hello", "   ", "x" * 2000, "v1.short.short", "v2." + "A" * 16 + "." + "B" * 30,
                         "v1." + "A" * 16 + "." + "B" * 30 + " trailing words"):
                res = client.post("/checkin", data={"note": note})
                self.assertEqual(res.status_code, 422, note)
            self.assertIn("encrypted", client.post("/checkin", data={"note": "hello"}).json()["detail"])
            self.assertEqual(self.store.checkins, {})

    def test_plaintext_edit_is_refused_and_leaves_the_entry_alone(self):
        with self.client() as client:
            self.register(client)
            client.post("/checkin", data={"note": enc_note("original")})
            res = client.put("/checkin/1", data={"note": "plain edit", "category": "journal"})
            self.assertEqual(res.status_code, 422)
            self.assertEqual(self.store.checkins[1]["progress_note"], enc_note("original"))

    def test_ciphertext_size_limit(self):
        with self.client() as client:
            self.register(client)
            header = "v1." + "A" * 16 + "."
            self.assertEqual(client.post("/checkin", data={"note": header + "x" * (16000 - len(header))}).status_code, 200)
            self.assertEqual(client.post("/checkin", data={"note": header + "x" * (16001 - len(header))}).status_code, 422)

    def test_stored_note_is_the_ciphertext_and_flagged_encrypted(self):
        with self.client() as client:
            self.register(client)
            client.post("/checkin", data={"note": enc_note("hello"), "category": "task"})
            row = self.store.checkins[1]
            self.assertEqual((row["progress_note"], row["note_encrypted"], row["image_encrypted"]),
                             (enc_note("hello"), True, False))
            item = client.get("/history?category=task").json()[0]
            self.assertEqual((item["progress_note"], item["note_encrypted"]), (enc_note("hello"), True))

    def test_upload_rejects_plain_images_and_spoofed_envelopes(self):
        with self.client() as client:
            self.register(client)
            for name, data in (("a.png", PNG), ("b.jpg", JPEG), ("evil.png", b"<html>not an image</html>"),
                               ("short.bin", b"MSE1"), ("fake.bin", b"XXXX" + bytes(64))):
                res = client.post("/checkin", data={"note": enc_note("hi")}, files={"image": (name, data, BIN)})
                self.assertEqual(res.status_code, 400, name)
            self.assertEqual(self.store.uploads, [])
            self.assertEqual(self.store.checkins, {})

    def test_encrypted_upload_is_stored_as_opaque_bytes(self):
        with self.client() as client:
            self.register(client)
            blob = enc_blob()
            ok = client.post("/checkin", data={"note": enc_note("hi")}, files={"image": ("a.jpg", blob, "image/jpeg")})
            self.assertEqual(ok.status_code, 200)
            path, content_type, size = self.store.uploads[0]
            self.assertEqual((content_type, size, path.endswith(".bin")), (BIN, len(blob), True))
            self.assertEqual(self.store.stored_files[path], blob)
            row = self.store.checkins[1]
            self.assertEqual((row["note_encrypted"], row["image_encrypted"]), (True, True))

    def test_upload_rejects_oversize(self):
        with self.client() as client:
            self.register(client)
            fits = enc_blob(extra=5 * 1024 * 1024 - len(PNG))  # a 5 MB photo plus the encryption overhead
            self.assertEqual(client.post("/checkin", data={"note": enc_note("a")}, files={"image": ("a.bin", fits, BIN)}).status_code, 200)
            big = enc_blob(extra=5 * 1024 * 1024 + 1024)  # more than the overhead allowance past 5 MB
            self.assertEqual(client.post("/checkin", data={"note": enc_note("b")}, files={"image": ("b.bin", big, BIN)}).status_code, 400)

    def test_edit_replacing_image_deletes_old_one_after_update(self):
        with self.client() as client:
            self.register(client)
            client.post("/checkin", data={"note": enc_note("n")}, files={"image": ("a.bin", enc_blob(), BIN)})
            old = self.store.checkins[1]["image_url"]
            res = client.put("/checkin/1", data={"note": enc_note("edited"), "category": "journal"},
                             files={"image": ("b.bin", enc_blob(JPEG), BIN)})
            self.assertEqual(res.status_code, 200)
            self.assertNotEqual(self.store.checkins[1]["image_url"], old)
            self.assertEqual(self.store.deleted_images, [old])

    def test_edit_can_remove_image(self):
        with self.client() as client:
            self.register(client)
            client.post("/checkin", data={"note": enc_note("n")}, files={"image": ("a.bin", enc_blob(), BIN)})
            old = self.store.checkins[1]["image_url"]
            res = client.put("/checkin/1", data={"note": enc_note("e"), "category": "journal", "remove_image": "true"})
            self.assertEqual(res.status_code, 200)
            self.assertIsNone(self.store.checkins[1]["image_url"])
            self.assertFalse(self.store.checkins[1]["image_encrypted"])
            self.assertEqual(self.store.deleted_images, [old])

    def test_edit_without_image_fields_keeps_image(self):
        with self.client() as client:
            self.register(client)
            client.post("/checkin", data={"note": enc_note("n")}, files={"image": ("a.bin", enc_blob(), BIN)})
            old = self.store.checkins[1]["image_url"]
            client.put("/checkin/1", data={"note": enc_note("edited"), "category": "journal"})
            self.assertEqual(self.store.checkins[1]["image_url"], old)
            self.assertTrue(self.store.checkins[1]["image_encrypted"])
            self.assertEqual(self.store.deleted_images, [])

    def test_history_survives_unsignable_legacy_image(self):
        def boom(_path):
            raise RuntimeError("storage down")

        with self.client() as client:
            self.register(client)
            # a photo saved before encryption existed is still served through a signed URL
            self.store.add_checkin(1, "old plaintext", "journal", "journal/old.png")
            with patch.object(main, "get_signed_url", boom):
                res = client.get("/history?category=journal")
            self.assertEqual(res.status_code, 200)
            self.assertIsNone(res.json()[0]["image_url"])


class StaticTests(AppTestCase):
    def test_icons_are_real_pngs(self):
        with self.client() as client:
            for path in ("/icon-192.png", "/icon-512.png"):
                res = client.get(path)
                self.assertEqual(res.headers["content-type"], "image/png")
                self.assertTrue(res.content.startswith(b"\x89PNG"))

    def test_health_and_home_answer_head_requests(self):
        # uptime monitors often probe with HEAD; a 405 makes a healthy app look down
        with self.client() as client:
            self.assertEqual(client.head("/health").status_code, 200)
            self.assertEqual(client.head("/").status_code, 200)
            self.assertEqual(client.get("/health").json(), {"status": "ok"})

    def test_service_worker_handles_push(self):
        with self.client() as client:
            res = client.get("/sw.js")
            self.assertIn("addEventListener(\"push\"", res.text)
            self.assertEqual(res.headers["cache-control"], "no-cache")


if __name__ == "__main__":
    unittest.main()
