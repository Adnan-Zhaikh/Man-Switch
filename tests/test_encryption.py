"""End-to-end encryption: the vault API, encrypted photos, and moving older plaintext entries over.

The cryptography itself runs in the browser and is tested in tests/vault.test.js (run from here too).
These tests cover what the server must guarantee around it: it stores only what it is given,
refuses plaintext, never overwrites a key by accident, and keeps the dead-man's switch working
without being able to read anything.
"""
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from fakes import JPEG, PNG, AppTestCase, enc_blob, enc_note, good_vault, main

BIN = "application/octet-stream"
ROOT = Path(__file__).resolve().parent.parent


class VaultApiTests(AppTestCase):
    def test_needs_login(self):
        with self.client() as client:
            self.assertEqual(client.get("/vault").status_code, 401)
            self.assertEqual(client.post("/vault", json=good_vault()).status_code, 401)
            self.assertEqual(client.put("/vault", json={**good_vault(), "password": "x", "expected_version": 1}).status_code, 401)

    def test_new_account_has_no_vault(self):
        with self.client() as client:
            self.register(client)
            self.assertEqual(client.get("/vault").json(), {"exists": False, "vault": None})

    def test_create_then_read_back(self):
        with self.client() as client:
            self.register(client)
            res = client.post("/vault", json=good_vault())
            self.assertEqual(res.status_code, 200, res.text)
            expected = {**good_vault(), "version": 1}
            self.assertEqual(res.json(), {"vault": expected})
            self.assertEqual(client.get("/vault").json(), {"exists": True, "vault": expected})

    def test_creating_twice_never_overwrites(self):
        with self.client() as client:
            self.register(client)
            client.post("/vault", json=good_vault())
            other = good_vault(wrapped_key="v1." + "Z" * 16 + "." + "z" * 64)
            self.assertEqual(client.post("/vault", json=other).status_code, 409)
            self.assertEqual(client.get("/vault").json()["vault"]["wrapped_key"], good_vault()["wrapped_key"])

    def test_malformed_vaults_are_refused(self):
        bad = [
            good_vault(kdf_salt="short"),
            good_vault(kdf_salt="s" * 23),
            good_vault(wrapped_key="plain text"),
            good_vault(wrapped_key="v1." + "A" * 16 + "." + "w" * 63),
            good_vault(recovery_wrapped_key="v2." + "B" * 16 + "." + "r" * 64),
            good_vault(kdf_iterations=299_999),
            good_vault(kdf_iterations=10_000_001),
            good_vault(kdf_iterations="lots"),
        ]
        with self.client() as client:
            self.register(client)
            for payload in bad:
                self.assertEqual(client.post("/vault", json=payload).status_code, 422, payload)
            missing = good_vault()
            del missing["recovery_wrapped_key"]
            self.assertEqual(client.post("/vault", json=missing).status_code, 422)
            self.assertEqual(self.store.vaults, {})

    def test_each_account_has_its_own_vault(self):
        with self.client() as a:
            self.register(a, "alice")
            a.post("/vault", json=good_vault())
        with self.client() as b:
            self.register(b, "bobby")
            self.assertFalse(b.get("/vault").json()["exists"])
            other = good_vault(kdf_salt="t" * 22)
            self.assertEqual(b.post("/vault", json=other).status_code, 200)
            self.assertEqual(b.get("/vault").json()["vault"]["kdf_salt"], "t" * 22)
        with self.client() as a:
            a.post("/auth/login", data={"username": "alice", "password": "strong-password"})
            self.assertEqual(a.get("/vault").json()["vault"]["kdf_salt"], "s" * 22)

    def _update(self, client, **over):
        payload = {**good_vault(kdf_salt="n" * 22), "password": "strong-password", "expected_version": 1}
        payload.update(over)
        return client.put("/vault", json=payload)

    def test_update_needs_the_account_password(self):
        with self.client() as client:
            self.register(client)
            client.post("/vault", json=good_vault())
            wrong = self._update(client, password="not-my-password")
            self.assertEqual(wrong.status_code, 403)
            self.assertEqual(client.get("/vault").json()["vault"], {**good_vault(), "version": 1})
            ok = self._update(client)
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual((ok.json()["vault"]["kdf_salt"], ok.json()["vault"]["version"]), ("n" * 22, 2))

    def test_update_refuses_a_stale_version(self):
        """Two devices changing the passphrase at once must not silently clobber each other."""
        with self.client() as client:
            self.register(client)
            client.post("/vault", json=good_vault())
            self.assertEqual(self._update(client).status_code, 200)
            stale = self._update(client, kdf_salt="m" * 22)
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(client.get("/vault").json()["vault"]["kdf_salt"], "n" * 22)

    def test_update_without_a_vault_is_404(self):
        with self.client() as client:
            self.register(client)
            self.assertEqual(self._update(client).status_code, 404)
            self.assertEqual(self.store.vaults, {})

    def test_update_is_rate_limited_so_the_password_cant_be_guessed_through_it(self):
        with self.client() as client:
            self.register(client)
            client.post("/vault", json=good_vault())
            codes = [self._update(client, password=f"guess-number-{i}").status_code for i in range(11)]
            self.assertEqual(codes[:10], [403] * 10)
            self.assertEqual(codes[10], 429)
            self.assertEqual(self._update(client).status_code, 429, "even the right password waits out the limit")

    def test_one_user_cannot_change_anothers_vault(self):
        with self.client() as a:
            self.register(a, "alice")
            a.post("/vault", json=good_vault())
        with self.client() as b:
            self.register(b, "bobby")
            self.assertEqual(self._update(b).status_code, 404)  # bob has no vault; alice's is untouched
        self.assertEqual(self.store.vaults[1]["kdf_salt"], "s" * 22)

    def test_deleting_an_account_removes_its_vault(self):
        with self.client() as bob:
            self.register(bob, "bobby")
            bob.post("/vault", json=good_vault())
        with self.client() as admin:
            self.make_admin(admin)
            self.assertEqual(admin.delete("/admin/api/users/1").status_code, 200)
        self.assertNotIn(1, self.store.vaults)


class EncryptedPhotoTests(AppTestCase):
    def _post_photo(self, client, blob=None):
        blob = enc_blob() if blob is None else blob
        client.post("/checkin", data={"note": enc_note("with photo")}, files={"image": ("p.bin", blob, BIN)})
        return blob

    def test_owner_gets_back_the_exact_ciphertext(self):
        with self.client() as client:
            self.register(client)
            blob = self._post_photo(client)
            res = client.get("/checkin/1/image")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.content, blob)
            self.assertEqual(res.headers["content-type"], BIN)
            self.assertEqual(res.headers["x-image-encrypted"], "1")
            self.assertEqual(res.headers["x-content-type-options"], "nosniff")
            self.assertIn("private", res.headers["cache-control"])
            self.assertIn("immutable", res.headers["cache-control"])

    def test_photo_is_private_to_its_owner(self):
        with self.client() as a:
            self.register(a, "alice")
            self._post_photo(a)
        with self.client() as b:
            self.register(b, "bobby")
            self.assertEqual(b.get("/checkin/1/image").status_code, 404)
        with self.client() as anon:
            self.assertEqual(anon.get("/checkin/1/image").status_code, 401)

    def test_missing_photo_and_missing_entry(self):
        with self.client() as client:
            self.register(client)
            client.post("/checkin", data={"note": enc_note("no photo")})
            self.assertEqual(client.get("/checkin/1/image").status_code, 404)
            self.assertEqual(client.get("/checkin/999/image").status_code, 404)

    def test_storage_failure_is_a_502_not_a_crash(self):
        with self.client() as client:
            self.register(client)
            self._post_photo(client)
            self.store.stored_files.clear()
            self.assertEqual(client.get("/checkin/1/image").status_code, 502)

    def test_history_points_encrypted_photos_at_the_app_and_changes_the_token_when_replaced(self):
        with self.client() as client:
            self.register(client)
            self._post_photo(client)
            first = client.get("/history?category=journal").json()[0]
            self.assertTrue(first["image_encrypted"])
            self.assertRegex(first["image_url"], r"^/checkin/1/image\?v=[0-9a-f]{16}$")
            client.put("/checkin/1", data={"note": enc_note("again"), "category": "journal"},
                       files={"image": ("q.bin", enc_blob(JPEG), BIN)})
            second = client.get("/history?category=journal").json()[0]
            self.assertNotEqual(first["image_url"], second["image_url"])

    def test_the_signed_storage_url_is_not_handed_out_for_encrypted_photos(self):
        with self.client() as client:
            self.register(client)
            self._post_photo(client)
            raw = client.get("/history").text
            self.assertNotIn("cdn.example", raw)
            self.assertNotIn(".bin", raw)  # nor the storage path


class LegacyEntryTests(AppTestCase):
    """Entries saved before encryption stay readable until the owner's browser converts them in place."""

    def _legacy(self, client, with_photo=True):
        self.register(client)
        path = "journal/old-photo.png" if with_photo else None
        if path:
            self.store.stored_files[path] = PNG
        self.store.add_checkin(1, "plain old entry", "journal", path)  # exactly how the old app saved it

    def test_legacy_rows_are_flagged_so_the_browser_knows_to_convert_them(self):
        with self.client() as client:
            self._legacy(client)
            item = client.get("/history").json()[0]
            self.assertEqual((item["progress_note"], item["note_encrypted"], item["image_encrypted"]),
                             ("plain old entry", False, False))
            self.assertEqual(item["image_url"], "https://cdn.example/journal/old-photo.png")

    def test_legacy_photo_is_served_through_the_app_so_the_browser_can_encrypt_it(self):
        with self.client() as client:
            self._legacy(client)
            res = client.get("/checkin/1/image")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.content, PNG)
            self.assertEqual(res.headers["content-type"], "image/png")
            self.assertEqual(res.headers["x-image-encrypted"], "0")
            self.assertEqual(res.headers["cache-control"], "private, no-store")

    def test_converting_an_entry_replaces_the_plaintext_and_deletes_the_old_photo(self):
        with self.client() as client:
            self._legacy(client)
            res = client.put("/checkin/1", data={"note": enc_note("converted"), "category": "journal"},
                             files={"image": ("p.bin", enc_blob(), BIN)})
            self.assertEqual(res.status_code, 200, res.text)
            row = self.store.checkins[1]
            self.assertEqual((row["progress_note"], row["note_encrypted"], row["image_encrypted"]),
                             (enc_note("converted"), True, True))
            self.assertNotEqual(row["image_url"], "journal/old-photo.png")
            self.assertEqual(self.store.deleted_images, ["journal/old-photo.png"])
            self.assertNotIn("plain old entry", client.get("/history").text)

    def test_converting_only_the_text_leaves_the_legacy_photo_flagged_so_it_is_retried(self):
        with self.client() as client:
            self._legacy(client)
            client.put("/checkin/1", data={"note": enc_note("text first"), "category": "journal"})
            row = self.store.checkins[1]
            self.assertEqual((row["note_encrypted"], row["image_encrypted"], row["image_url"]),
                             (True, False, "journal/old-photo.png"))
            self.assertEqual(self.store.deleted_images, [])
            item = client.get("/history").json()[0]
            self.assertTrue(item["image_url"].startswith("https://cdn.example/"))

    def test_a_failed_conversion_keeps_the_original_and_cleans_up_the_new_upload(self):
        with self.client() as client:
            self._legacy(client)
            with patch.object(main, "update_checkin", side_effect=RuntimeError("db down")):
                with self.assertRaises(RuntimeError):
                    client.put("/checkin/1", data={"note": enc_note("x"), "category": "journal"},
                               files={"image": ("p.bin", enc_blob(), BIN)})
            self.assertEqual(self.store.checkins[1]["progress_note"], "plain old entry")
            self.assertEqual(self.store.checkins[1]["image_url"], "journal/old-photo.png")
            self.assertEqual(len(self.store.deleted_images), 1)  # the new upload, not the original photo
            self.assertNotEqual(self.store.deleted_images[0], "journal/old-photo.png")


    def test_history_exposes_a_revision_that_every_edit_bumps(self):
        with self.client() as client:
            self._legacy(client, with_photo=False)
            self.assertEqual(client.get("/history").json()[0]["rev"], 0)
            client.put("/checkin/1", data={"note": enc_note("one"), "category": "journal"})
            self.assertEqual(client.get("/history").json()[0]["rev"], 1)

    def test_a_conversion_never_overwrites_an_edit_made_since_it_was_read(self):
        """Edit on one device while another is converting older entries: the conversion must lose."""
        with self.client() as client:
            self._legacy(client, with_photo=False)
            seen_rev = client.get("/history").json()[0]["rev"]
            client.put("/checkin/1", data={"note": enc_note("fresh edit"), "category": "journal"})
            stale = client.put("/checkin/1", data={"note": enc_note("stale conversion"), "category": "journal",
                                                   "if_rev": str(seen_rev)})
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(self.store.checkins[1]["progress_note"], enc_note("fresh edit"))

    def test_a_conversion_at_the_current_revision_applies(self):
        with self.client() as client:
            self._legacy(client, with_photo=False)
            rev = client.get("/history").json()[0]["rev"]
            ok = client.put("/checkin/1", data={"note": enc_note("converted"), "category": "journal", "if_rev": str(rev)})
            self.assertEqual(ok.status_code, 200)
            self.assertTrue(self.store.checkins[1]["note_encrypted"])

    def test_a_rejected_conversion_uploads_nothing_and_deletes_nothing(self):
        with self.client() as client:
            self._legacy(client)
            client.put("/checkin/1", data={"note": enc_note("edited"), "category": "journal"})
            res = client.put("/checkin/1", data={"note": enc_note("late"), "category": "journal", "if_rev": "0"},
                             files={"image": ("p.bin", enc_blob(), BIN)})
            self.assertEqual(res.status_code, 409)
            self.assertEqual(self.store.uploads, [])
            self.assertEqual(self.store.deleted_images, [])
            self.assertEqual(self.store.checkins[1]["image_url"], "journal/old-photo.png")

    def test_a_conversion_that_loses_the_race_inside_the_database_cleans_up_its_upload(self):
        with self.client() as client:
            self._legacy(client)
            real = self.store.update_checkin

            def edited_in_between(*args, **kwargs):
                real(1, 1, enc_note("someone else"), "journal", None, False, True, False)  # lands first
                return real(*args, **kwargs)

            with patch.object(main, "update_checkin", edited_in_between):
                res = client.put("/checkin/1", data={"note": enc_note("late"), "category": "journal", "if_rev": "0"},
                                 files={"image": ("p.bin", enc_blob(), BIN)})
            self.assertEqual(res.status_code, 409)
            self.assertEqual(self.store.checkins[1]["progress_note"], enc_note("someone else"))
            self.assertEqual(len(self.store.deleted_images), 1)
            self.assertNotEqual(self.store.deleted_images[0], "journal/old-photo.png")


class SwitchStillWorksTests(AppTestCase):
    """The server can't read entries any more, but the deadline and dashboard only need timestamps."""

    def test_encrypted_posts_reset_the_deadline_and_count_as_activity(self):
        with self.client() as client:
            self.register(client)
            self.assertIsNone(client.get("/pulse").json()["last_checkin"])
            client.post("/checkin", data={"note": enc_note("hello"), "category": "journal"})
            stamp = self.store.checkins[1]["timestamp"]
            self.assertEqual(client.get("/pulse").json()["last_checkin"], stamp)
            self.assertEqual(self.store.get_users_for_deadline_check()[0]["last_checkin"], stamp)
            dash = client.get("/dashboard?range=7&tz=UTC")
            self.assertEqual(dash.status_code, 200, dash.text)
            self.assertNotIn(enc_note("hello"), dash.text)

    def test_hold_to_confirm_check_ins_stay_plain_and_out_of_the_journal(self):
        with self.client() as client:
            self.register(client)
            client.post("/pulse", json={"mood": "good"})
            row = self.store.checkins[1]
            self.assertEqual((row["category"], row["note_encrypted"]), ("pulse", False))
            self.assertEqual(client.get("/history").json(), [])


class StaticAssetTests(AppTestCase):
    def test_vault_script_is_served_fresh(self):
        with self.client() as client:
            res = client.get("/vault.js")
            self.assertEqual(res.status_code, 200)
            self.assertIn("javascript", res.headers["content-type"])
            self.assertEqual(res.headers["cache-control"], "no-cache")
            self.assertIn("MSVault", res.text)

    def test_page_is_revalidated_so_an_old_copy_cant_post_old_format_data(self):
        with self.client() as client:
            res = client.get("/")
            self.assertEqual(res.headers["cache-control"], "no-cache")
            self.assertIn('<script src="/vault.js"></script>', res.text)


class FrontEndGuards(unittest.TestCase):
    """Cheap regression guards on the single-file page: journal data must only leave it encrypted."""

    HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")

    def test_journal_requests_send_ciphertext_not_the_typed_text(self):
        # every place the page appends a note to a form must pass it through encryption first
        appends = re.findall(r'fd\.append\("note",([^)]*\)?)\)', self.HTML)
        self.assertGreaterEqual(len(appends), 3, "post, edit and migration should each send a note")
        for expr in appends:
            self.assertTrue(expr.startswith("await MSVault.encryptText(") or expr == "envelope", expr)

    def test_photos_are_encrypted_before_upload(self):
        self.assertNotIn('fd.append("image",file)', self.HTML)
        self.assertNotIn('fd.append("image",editFile)', self.HTML)
        self.assertIn("MSVault.encryptBytes", self.HTML)

    def test_key_material_is_not_logged_or_put_in_web_storage(self):
        for bad in ("localStorage.setItem(\"dek", "lsSet(\"dek", "console.log(V.key", "sessionStorage"):
            self.assertNotIn(bad, self.HTML)


class VaultJsTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js isn't installed")
    def test_crypto_module_passes_its_node_tests(self):
        result = subprocess.run(
            ["node", "--test", str(ROOT / "tests" / "vault.test.js")],
            capture_output=True, text=True, timeout=300,
        )
        self.assertEqual(result.returncode, 0, result.stdout[-3000:] + result.stderr[-1000:])


if __name__ == "__main__":
    unittest.main()
