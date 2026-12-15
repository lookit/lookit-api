from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django_dynamic_fixture import G

from accounts.backends import TWO_FACTOR_AUTH_SESSION_KEY
from accounts.models import Child, GoogleAuthenticatorTOTP, User
from exp.admin import ResponseAdmin, StudyAdmin
from studies.models import Lab, Response, Study, StudyType


class StudyAdminTestCase(TestCase):
    def setUp(self):
        self.admin = StudyAdmin(Study, AdminSite())
        self.request = RequestFactory().get("/")
        self.request.user = G(User, is_superuser=True, is_staff=True)

    def test_study_type_is_editable_when_creating_a_study(self):
        self.assertNotIn(
            "study_type", self.admin.get_readonly_fields(self.request, obj=None)
        )

    def test_study_type_is_read_only_on_an_existing_study(self):
        study = G(Study, lab=G(Lab), study_type=StudyType.get_ember_frame_player())
        self.assertIn("study_type", self.admin.get_readonly_fields(self.request, study))


class ResponseAdminTallyFieldsTestCase(TestCase):
    """The tally fields are shown to staff but can't be edited in the admin."""

    TALLY_FIELDS = (
        "is_tallied",
        "is_tallied_researcher_override",
        "effective_tallied_status",
        "tally_settled_at",
    )

    def setUp(self):
        self.admin = ResponseAdmin(Response, AdminSite())
        self.request = RequestFactory().get("/")
        self.superuser = G(User, is_active=True, is_superuser=True, is_staff=True)
        self.request.user = self.superuser
        study = G(Study, lab=G(Lab), study_type=StudyType.get_external())
        self.response = Response.objects.create(
            study=study,
            child=G(Child, user=G(User)),
            study_type=study.study_type,
            is_tallied_researcher_override=False,
        )

    def test_tally_fields_are_shown_and_read_only(self):
        form_fields = self.admin.get_form(self.request, self.response).base_fields
        shown = self.admin.get_fields(self.request, self.response)
        for field in self.TALLY_FIELDS:
            with self.subTest(field=field):
                self.assertIn(field, self.admin.list_display)
                self.assertIn(field, shown)
                self.assertNotIn(field, form_fields)

    def test_effective_tallied_status_uses_the_researcher_override(self):
        for is_tallied, override, expected in (
            (True, None, True),
            (False, None, False),
            (True, False, False),
            (False, True, True),
        ):
            with self.subTest(is_tallied=is_tallied, override=override):
                self.response.is_tallied = is_tallied
                self.response.is_tallied_researcher_override = override
                self.assertEqual(
                    self.admin.effective_tallied_status(self.response), expected
                )

    def test_list_and_change_pages_render(self):
        # The admin site requires two-factor authentication
        GoogleAuthenticatorTOTP.objects.create(user=self.superuser, activated=True)
        self.client.force_login(self.superuser)
        session = self.client.session
        session[TWO_FACTOR_AUTH_SESSION_KEY] = True
        session.save()
        for url in (
            reverse("admin:studies_response_changelist"),
            reverse("admin:studies_response_change", args=[self.response.pk]),
        ):
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertEqual(page.status_code, 200)
                self.assertContains(page, "Effective is tallied")


class ResponseAdminSearchTestCase(TestCase):
    """Staff can find responses by ID, UUID, child UUID, study UUID or study name."""

    def setUp(self):
        superuser = G(User, is_active=True, is_superuser=True, is_staff=True)
        # The admin site requires two-factor authentication
        GoogleAuthenticatorTOTP.objects.create(user=superuser, activated=True)
        self.client.force_login(superuser)
        session = self.client.session
        session[TWO_FACTOR_AUTH_SESSION_KEY] = True
        session.save()

        study_type = StudyType.get_external()
        self.study = G(Study, lab=G(Lab), study_type=study_type, name="Word learning")
        other_study = G(Study, lab=G(Lab), study_type=study_type, name="Color game")
        self.child = G(Child, user=G(User))
        self.response = Response.objects.create(
            study=self.study, child=self.child, study_type=study_type
        )
        self.other_response = Response.objects.create(
            study=other_study, child=G(Child, user=G(User)), study_type=study_type
        )

    def search(self, term):
        page = self.client.get(
            reverse("admin:studies_response_changelist"), {"q": term}
        )
        self.assertEqual(page.status_code, 200)
        return set(page.context["cl"].result_list)

    def test_search_finds_the_matching_response(self):
        for term in (
            str(self.response.pk),
            str(self.response.uuid),
            str(self.child.uuid),
            str(self.study.uuid),
            "word learn",
        ):
            with self.subTest(term=term):
                self.assertEqual(self.search(term), {self.response})

    def test_ids_must_match_exactly(self):
        # Part of a UUID doesn't match, and an ID doesn't match longer IDs containing it
        self.assertEqual(self.search(str(self.response.uuid)[:8]), set())
        self.assertNotIn(self.response, self.search(f"{self.response.pk}0"))

    def test_search_with_no_matches(self):
        self.assertEqual(self.search("no such study"), set())
