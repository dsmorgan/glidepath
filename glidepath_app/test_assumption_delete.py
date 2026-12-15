from django.test import TestCase
from django.urls import reverse

from .models import AssumptionUpload, User


class DeleteAssumptionUploadRoleTests(TestCase):
    """delete_assumption_upload authorizes on the logged-in user, not the selected user."""

    def setUp(self):
        self.admin = User.objects.create(username="admin", email="admin@example.com", role=0)
        self.member = User.objects.create(username="member", email="member@example.com", role=1)
        self.upload = AssumptionUpload.objects.create(
            file_datetime="Test 2025", upload_type="blackrock", filename="a.xlsx"
        )

    def _login(self, user, selected=None):
        session = self.client.session
        session["user_id"] = str(user.id)
        session["is_admin"] = user.is_admin()
        if selected is not None:
            session["selected_user_id"] = str(selected.id)
        session.save()

    def _delete(self):
        return self.client.post(reverse("delete_assumption_upload", args=[self.upload.id]))

    def test_admin_acting_as_non_admin_can_delete(self):
        self._login(self.admin, selected=self.member)
        self._delete()
        self.assertFalse(AssumptionUpload.objects.filter(id=self.upload.id).exists())

    def test_non_admin_gets_403_and_upload_survives(self):
        self._login(self.member)
        self.assertEqual(self._delete().status_code, 403)
        self.assertTrue(AssumptionUpload.objects.filter(id=self.upload.id).exists())
