import re
from datetime import date, timedelta
from unittest import mock

from django.template.defaultfilters import date as date_filter
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_dynamic_fixture import G
from guardian.shortcuts import assign_perm

from accounting import services as accounting
from accounting.models import GrantType, StudyScope, Unit
from accounts.backends import TWO_FACTOR_AUTH_SESSION_KEY
from accounts.models import User
from studies.models import Lab, Study, StudyType
from studies.permissions import LabPermission


class Force2FAClient(Client):
    """For convenience, let's just pretend everyone is two-factor auth'd."""

    @property
    def session(self):
        _session = super().session
        _session[TWO_FACTOR_AUTH_SESSION_KEY] = True
        return _session


# run celery .delay() tasks right away and propagate errors.
# Ideally to test celery tasks we would mock per
# https://docs.celeryproject.org/en/stable/userguide/testing.html
# but for these views the celery tasks are relatively unimportant and
# we're happy just checking there aren't errors when emails are sent.
@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
@override_settings(CELERY_TASK_EAGER_PROPAGATES=True)
class LabViewsTestCase(TestCase):
    def setUp(self):
        self.client = Force2FAClient()

        self.lab = G(Lab, name="ECCL", institution="MIT", approved_to_test=False)
        self.lab2 = G(Lab, name="Second lab")
        self.researcher = G(
            User, is_active=True, is_researcher=True, given_name="Alice"
        )
        self.researcher_outside_lab = G(
            User, is_active=True, is_researcher=True, given_name="Bobbington"
        )
        self.researcher_in_lab = G(
            User, is_active=True, is_researcher=True, given_name="Candice"
        )
        self.lab.researchers.add(self.researcher)
        self.lab.researchers.add(self.researcher_in_lab)
        self.lab.member_group.user_set.add(self.researcher_in_lab)
        self.lab.save()

        self.study_type = G(StudyType, name="default", id=1)
        self.study = G(
            Study, creator=self.researcher, study_type=self.study_type, lab=self.lab
        )
        self.study.researcher_group.user_set.add(self.researcher_in_lab)

        self.superuser = G(User, is_active=True, is_researcher=True, is_superuser=True)
        self.participant = G(User, is_active=True)

        self.create_lab_url = reverse("exp:lab-create")
        self.lab_detail_url = reverse("exp:lab-detail", kwargs={"pk": self.lab.pk})
        self.lab_members_url = reverse("exp:lab-members", kwargs={"pk": self.lab.pk})
        self.lab_list_url = reverse("exp:lab-list")
        self.lab2_request_url = reverse("exp:lab-request", kwargs={"pk": self.lab2.pk})
        self.lab_update_url = reverse("exp:lab-edit", kwargs={"pk": self.lab.pk})

    # Lab detail view: balances are shown to lab members and superusers
    def testLabDetailShowsLedgerBalancesToMembersAndSuperusers(self):
        accounting.grant(self.lab, 1000, Unit.POINT, GrantType.TOP_UP)
        accounting.grant(
            self.lab, 200, Unit.POINT, GrantType.STUDY_ALLOWANCE, study=self.study
        )
        accounting.grant(
            self.lab,
            2,
            Unit.STUDY_CREDIT,
            GrantType.COMPLIMENTARY,
            points_per_credit=200,
        )
        # Another lab's points never appear on this lab's page.
        accounting.grant(self.lab2, 50, Unit.POINT, GrantType.TOP_UP)

        for user in (self.superuser, self.researcher_in_lab):
            client = Force2FAClient()
            client.force_login(user)
            page = client.get(self.lab_detail_url)
            self.assertEqual(
                page.context["ledger_balances"],
                {
                    "study_credits": 2,
                    "study_credits_by_points": [(200, "", 2)],
                    "study_credits_unlimited": [],
                    "points_total": 1200,
                    "points_unassigned": [("", 1000)],
                    "points_by_study": [(self.study, 200)],
                    "points_other_studies": None,
                    "scheduled": [],
                },
            )
            self.assertContains(page, "CHS License, Balances and Usage", count=1)
            self.assertNotContains(page, "Superusers only")
            self.assertNotContains(page, "Available from")
            self.assertNotContains(
                page, '<td colspan="2" class="fst-italic ps-4">None</td>'
            )
            # The license comes first, then the balances, then past usage.
            content = page.content.decode()
            positions = [
                content.index(text)
                for text in (
                    "is using Children Helping Science under",
                    "Current balances</h2>",
                    "Past usage</h2>",
                    "Last 12 months",
                )
            ]
            self.assertEqual(positions, sorted(positions))

        client = Force2FAClient()
        client.force_login(self.researcher_outside_lab)
        page = client.get(self.lab_detail_url)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("ledger_balances", page.context)
        self.assertNotContains(page, "CHS License, Balances and Usage")

    # Lab detail view: a member who can't open a study sees its points but not its name
    def testLabDetailDoesNotNameStudiesTheMemberCannotSee(self):
        self.study.name = "Confidential study"
        self.study.save()
        accounting.grant(
            self.lab, 200, Unit.POINT, GrantType.STUDY_ALLOWANCE, study=self.study
        )
        accounting.grant(
            self.lab,
            50,
            Unit.POINT,
            GrantType.STUDY_ALLOWANCE,
            study=self.study,
            granted_at=timezone.now() + timedelta(days=10),
        )
        # In the lab, but in none of its permission groups.
        member = G(User, is_active=True, is_researcher=True)
        self.lab.researchers.add(member)
        self.client.force_login(member)
        page = self.client.get(self.lab_detail_url)
        balances = page.context["ledger_balances"]
        self.assertEqual(balances["points_by_study"], [])
        self.assertEqual(balances["points_other_studies"], 200)
        self.assertEqual(balances["points_total"], 200)
        self.assertNotContains(page, "Confidential study")
        self.assertContains(page, "Studies you don't have access to")
        self.assertContains(page, "A study you don't have access to")

    def _license_text(self):
        self.client.force_login(self.researcher_in_lab)
        content = self.client.get(self.lab_detail_url).content.decode()
        box = re.search(r'border-primary mb-4 p-3">(.*?)</div>', content, re.S)
        return " ".join(box.group(1).split())

    # Lab detail view: with no qualifying active credit lot, the lab has no license
    def testLabDetailSaysWhenLabHasNoLicense(self):
        now = timezone.now()
        no_license = (
            "The ECCL does not have an active membership or study license with CHS. "
            f"Please contact {accounting.SUPPORT_CONTACT} for study credits."
        )
        self.assertEqual(self._license_text(), no_license)

        # None of these count: points, another grant type, another lab's credits, a lot
        # that has not started, and one corrected away entirely.
        def credits(lab, grant_type, **kwargs):
            return accounting.grant(
                lab, 1, Unit.STUDY_CREDIT, grant_type, points_per_credit=200, **kwargs
            )

        accounting.grant(self.lab, 100, Unit.POINT, GrantType.MEMBERSHIP)
        credits(self.lab, GrantType.ADJUSTMENT)
        credits(self.lab2, GrantType.MEMBERSHIP)
        credits(self.lab, GrantType.MEMBERSHIP, granted_at=now + timedelta(days=5))
        mistake = credits(self.lab, GrantType.MEMBERSHIP)
        accounting.correct_lot(mistake, -1, reason="Wrong lab", actor=self.superuser)
        self.assertEqual(self._license_text(), no_license)

        # Nor does one that has expired.
        credits(self.lab, GrantType.MEMBERSHIP, expires_at=now + timedelta(days=5))
        self.assertIn("under a membership until", self._license_text())
        with mock.patch("exp.views.lab.timezone") as view_timezone:
            view_timezone.now.return_value = now + timedelta(days=5)
            credits_page = self.client.get(self.lab_detail_url)
        # By then, the membership that had not started yet has begun.
        self.assertEqual(credits_page.context["license_description"], "a membership")

    # Lab detail view: the license is named by grant type, until the lot's last day
    def testLabDetailDescribesLicenseByGrantTypeAndExpiry(self):
        year = timezone.now().year + 1
        expected = "The ECCL is using Children Helping Science under {}."

        # From the lowest precedence to the highest, so each one replaces the last.
        for month, grant_type, description in (
            (12, GrantType.COMPLIMENTARY, "a complimentary license"),
            (11, GrantType.PROMOTIONAL, "a promotional license"),
            (10, GrantType.STUDY_LICENSE, "a single-study license"),
        ):
            accounting.grant(
                self.lab,
                1,
                Unit.STUDY_CREDIT,
                grant_type,
                points_per_credit=200,
                expires_at=accounting.accounting_midnight(date(year, month, 1)),
            )
            last_day = accounting.format_day(date(year, month, 1) - timedelta(days=1))
            self.assertEqual(
                self._license_text(), expected.format(f"{description} until {last_day}")
            )

        # An unlimited lot counts, and the latest expiry of a type is shown.
        for month in (6, 8, 7):
            accounting.grant_unlimited_credits(
                self.lab,
                GrantType.MEMBERSHIP,
                expires_at=accounting.accounting_midnight(date(year, month, 1)),
            )
        self.assertEqual(
            self._license_text(), expected.format(f"a membership until July 31, {year}")
        )

        # A lot that never expires has no "until".
        accounting.grant(
            self.lab,
            1,
            Unit.STUDY_CREDIT,
            GrantType.MEMBERSHIP,
            points_per_credit=200,
        )
        self.assertEqual(self._license_text(), expected.format("a membership"))

    # Lab detail view: superusers see balances on labs they are not a member of
    def testLabDetailShowsEmptyLedgerToSuperuserOutsideLab(self):
        self.client.force_login(self.superuser)
        page = self.client.get(self.lab_detail_url)
        self.assertFalse(page.context["in_this_lab"])
        self.assertContains(page, "CHS License, Balances and Usage", count=1)
        self.assertEqual(page.context["ledger_balances"]["points_total"], 0)

    # Lab detail view: study credits are grouped by points per credit
    def testLabDetailGroupsStudyCreditsByPointsPerCredit(self):
        for amount, points_per_credit in ((2, 200), (1, 100), (3, 200)):
            accounting.grant(
                self.lab,
                amount,
                Unit.STUDY_CREDIT,
                GrantType.COMPLIMENTARY,
                points_per_credit=points_per_credit,
            )
        self.client.force_login(self.superuser)
        balances = self.client.get(self.lab_detail_url).context["ledger_balances"]
        self.assertEqual(balances["study_credits"], 6)
        self.assertEqual(
            balances["study_credits_by_points"], [(200, "", 5), (100, "", 1)]
        )

    # Lab detail view: points and credits that only some study types can use say so
    def testLabDetailShowsStudyTypesOfPointsAndCredits(self):
        for amount, scope in (
            (500, StudyScope.EXTERNAL_ONLY),
            (300, StudyScope.ANY),
            (40, StudyScope.INTERNAL_ONLY),
            (60, StudyScope.INTERNAL_ONLY),
        ):
            accounting.grant(
                self.lab, amount, Unit.POINT, GrantType.TOP_UP, study_scope=scope
            )
        for amount, scope in ((3, StudyScope.EXTERNAL_ONLY), (2, StudyScope.ANY)):
            accounting.grant(
                self.lab,
                amount,
                Unit.STUDY_CREDIT,
                GrantType.COMPLIMENTARY,
                points_per_credit=100,
                study_scope=scope,
            )
        self.client.force_login(self.superuser)
        page = self.client.get(self.lab_detail_url)
        balances = page.context["ledger_balances"]
        self.assertEqual(
            balances["points_unassigned"],
            [
                ("", 300),
                (" (internal studies only)", 100),
                (" (external studies only)", 500),
            ],
        )
        self.assertEqual(balances["points_total"], 900)
        self.assertEqual(
            balances["study_credits_by_points"],
            [(100, "", 2), (100, " (external studies only)", 3)],
        )
        self.assertEqual(balances["study_credits"], 5)
        for label, amount in (
            ("Unassigned", 300),
            ("Unassigned (internal studies only)", 100),
            ("Unassigned (external studies only)", 500),
            ("100 points per credit", 2),
            ("100 points per credit (external studies only)", 3),
        ):
            self.assertRegex(
                page.content.decode(),
                rf">{re.escape(label)}</th>\s*<td class=\"text-end\">{amount}</td>",
            )

    # Lab detail view: "Unassigned" isn't shown as 0 beside points of a limited type
    def testLabDetailShowsOnlyLimitedUnassignedPoints(self):
        self.client.force_login(self.superuser)
        balances = self.client.get(self.lab_detail_url).context["ledger_balances"]
        self.assertEqual(balances["points_unassigned"], [("", 0)])

        accounting.grant(
            self.lab,
            500,
            Unit.POINT,
            GrantType.TOP_UP,
            study_scope=StudyScope.EXTERNAL_ONLY,
        )
        balances = self.client.get(self.lab_detail_url).context["ledger_balances"]
        self.assertEqual(
            balances["points_unassigned"], [(" (external studies only)", 500)]
        )

    # Lab detail view: a lab with no study-specific points shows "None" under the heading
    def testLabDetailShowsZeroPointsForCreditOnlyLab(self):
        accounting.grant(
            self.lab,
            1,
            Unit.STUDY_CREDIT,
            GrantType.PROMOTIONAL,
            points_per_credit=20,
        )
        self.client.force_login(self.superuser)
        page = self.client.get(self.lab_detail_url)
        balances = page.context["ledger_balances"]
        self.assertEqual(balances["study_credits"], 1)
        self.assertEqual(balances["study_credits_by_points"], [(20, "", 1)])
        self.assertContains(page, "20 points per credit")
        self.assertEqual(balances["points_by_study"], [])
        self.assertRegex(
            page.content.decode(),
            r'<th scope="row" class="fw-normal border-bottom-0">Study-Specific</th>\s*'
            r'<td class="border-bottom-0"></td>\s*</tr>\s*'
            r'<tr>\s*<td colspan="2" class="fst-italic ps-4">None</td>',
        )

    # Lab detail view: a lot granted for a later date is scheduled, not in the totals
    def testLabDetailListsFutureLotsAsScheduledOutsideTotals(self):
        now = timezone.now()
        accounting.grant(self.lab, 1000, Unit.POINT, GrantType.TOP_UP)
        # Next month of a fee waiver (P26): a pool lot restricted to internal studies.
        next_month = accounting.grant(
            self.lab,
            300,
            Unit.POINT,
            GrantType.COMPLIMENTARY,
            granted_at=now + timedelta(days=31),
            study_scope=StudyScope.INTERNAL_ONLY,
        )
        study_lot = accounting.grant(
            self.lab,
            50,
            Unit.POINT,
            GrantType.STUDY_ALLOWANCE,
            study=self.study,
            granted_at=now + timedelta(days=10),
        )
        credit_lot = accounting.grant(
            self.lab,
            2,
            Unit.STUDY_CREDIT,
            GrantType.COMPLIMENTARY,
            points_per_credit=200,
            granted_at=now + timedelta(days=62),
        )

        self.client.force_login(self.superuser)
        page = self.client.get(self.lab_detail_url)
        balances = page.context["ledger_balances"]
        self.assertEqual(balances["points_total"], 1000)
        self.assertEqual(balances["points_unassigned"], [("", 1000)])
        self.assertEqual(balances["points_by_study"], [])
        self.assertEqual(balances["study_credits"], 0)
        self.assertEqual(balances["study_credits_by_points"], [])
        self.assertEqual(balances["study_credits_unlimited"], [])
        self.assertEqual(
            balances["scheduled"],
            [
                {"lot": lot, "unlimited": None, "can_see_study": lot == study_lot}
                for lot in (study_lot, next_month, credit_lot)
            ],
        )
        content = page.content.decode()
        self.assertIn("Scheduled</h3>", content)
        self.assertRegex(
            content,
            r"Unassigned\s*\(internal studies only\)\s*</td>\s*"
            r'<td class="text-end">\s*300 points',
        )
        # Templates show dates in local time; the filter called directly does not convert.
        available_from = date_filter(
            timezone.localtime(next_month.granted_at), "N j, Y"
        )
        self.assertIn(f"<td>{available_from}</td>", content)
        self.assertRegex(
            content,
            rf">{re.escape(self.study.name)}</a>\s*</td>\s*"
            r'<td class="text-end">\s*50 points',
        )
        self.assertIn("2 study credits (200 points per credit)", content)

        # Once its date has passed, the lot is in the totals and no longer scheduled.
        # Only the view's clock moves, so the session stays valid.
        with mock.patch("exp.views.lab.timezone") as view_timezone:
            view_timezone.now.return_value = now + timedelta(days=40)
            balances = self.client.get(self.lab_detail_url).context["ledger_balances"]
        self.assertEqual(balances["points_total"], 1350)
        self.assertEqual(
            balances["points_unassigned"],
            [("", 1000), (" (internal studies only)", 300)],
        )
        self.assertEqual(balances["points_by_study"], [(self.study, 50)])
        self.assertEqual(balances["study_credits"], 0)
        self.assertEqual(
            balances["scheduled"],
            [{"lot": credit_lot, "unlimited": None, "can_see_study": False}],
        )

    # Create lab view: can get as researcher
    def testCanGetCreateLabViewAsResearcher(self):
        self.client.force_login(self.researcher)
        page = self.client.get(self.create_lab_url)
        self.assertEqual(
            page.status_code, 200, "Unable to get create lab view as researcher"
        )
        self.assertTemplateUsed(
            page,
            "studies/lab_create.html",
            "Incorrect template used for displaying create lab form",
        )

    # Create lab view: can create new lab as researcher
    def testCanCreateNewLabAsResearcher(self):
        self.client.force_login(self.researcher)
        post_data = {
            "name": "New lab",
            "principal_investigator_name": "Jane Smith",
            "institution": "MIT",
            "contact_email": "abc@def.org",
            "contact_phone": "(123) 456-7890",
            "lab_website": "https://mit.edu",
            "description": "ABCDEFG",
            "irb_contact_info": "how to reach the IRB",
            "slug": "new-lab",
        }
        page = self.client.post(self.create_lab_url, post_data)
        self.assertEqual(page.status_code, 302, "Unable to create lab as researcher")

    # Create lab view: cannot get as participant
    def testCanGetCreateLabViewAsParticipant(self):
        self.client.force_login(self.participant)
        page = self.client.get(self.create_lab_url)
        self.assertEqual(
            page.status_code, 403, "Participant is able to create a new lab!"
        )

    # Lab detail view: can see as researcher
    def testCanGetLabDetailViewAsResearcher(self):
        self.client.force_login(self.researcher)
        page = self.client.get(self.lab_detail_url)
        self.assertEqual(
            page.status_code, 200, "Unable to get lab detail view as researcher"
        )
        self.assertTemplateUsed(
            page,
            "studies/lab_detail.html",
            "Incorrect template used for displaying lab detail page",
        )

    # Lab detail view: only links to pages the researcher can actually open
    def testLabDetailViewLinksWithoutPerms(self):
        # In the lab, but no lab admin permissions
        self.client.force_login(self.researcher)
        page = self.client.get(self.lab_detail_url)
        self.assertNotContains(
            page,
            f'href="{self.lab_update_url}"',
            msg_prefix="Edit lab link shown to researcher without edit permissions",
        )
        self.assertContains(page, f'href="{self.lab_members_url}"')

    def testLabDetailViewLinksOutsideLab(self):
        self.client.force_login(self.researcher_outside_lab)
        page = self.client.get(self.lab_detail_url)
        self.assertNotContains(page, f'href="{self.lab_update_url}"')
        self.assertNotContains(
            page,
            f'href="{self.lab_members_url}"',
            msg_prefix="Lab members link shown to researcher outside the lab",
        )

    def testLabDetailViewLinksWithPerms(self):
        assign_perm(LabPermission.EDIT_LAB_METADATA.codename, self.researcher, self.lab)
        self.client.force_login(self.researcher)
        page = self.client.get(self.lab_detail_url)
        self.assertContains(
            page,
            f'href="{self.lab_update_url}"',
            msg_prefix="Edit lab link hidden from researcher with edit permissions",
        )
        self.assertContains(page, f'href="{self.lab_members_url}"')

    def assertActiveTab(self, page, url):
        """Exactly one tab is active, and it links to url."""
        self.assertTemplateUsed(page, "studies/_lab_nav_tabs.html")
        self.assertContains(page, 'class="nav-link active"', count=1)
        self.assertRegex(
            page.content.decode(),
            rf'<a href="{re.escape(url)}"\s+class="nav-link active" aria-current="page"',
        )

    # Lab nav tabs: on the detail, edit and members pages, with the current page active
    def testLabNavTabsMarkCurrentPage(self):
        assign_perm(LabPermission.EDIT_LAB_METADATA.codename, self.researcher, self.lab)
        self.client.force_login(self.researcher)
        urls = [self.lab_detail_url, self.lab_update_url, self.lab_members_url]
        for current in urls:
            with self.subTest(current=current):
                page = self.client.get(current)
                self.assertActiveTab(page, current)
                for url in urls:
                    self.assertContains(page, f'<a href="{url}"')

    def testLabNavTabsHideEditFromMembersPageWithoutPerms(self):
        self.client.force_login(self.researcher)
        page = self.client.get(self.lab_members_url)
        self.assertActiveTab(page, self.lab_members_url)
        self.assertNotContains(page, f'href="{self.lab_update_url}"')

    def testLabNavTabsLinkToStudiesFilteredByLab(self):
        # Characters that would break the link or the page if they weren't escaped
        self.lab.name = "Cats & Dogs/<b>Kids</b> #1"
        self.lab.save()
        other_study = G(
            Study,
            name="Study in another lab",
            creator=self.researcher,
            study_type=self.study_type,
            lab=self.lab2,
        )
        self.client.force_login(self.superuser)
        page = self.client.get(self.lab_detail_url)
        self.assertNotContains(page, "<b>Kids</b>")
        link = re.search(
            r'href="([^"]+)"\s+class="nav-link">View all studies from this lab',
            page.content.decode(),
        )
        self.assertIsNotNone(link, "No link to the lab's studies")
        self.assertTrue(link[1].startswith(reverse("exp:study-list") + "?lab="))
        studies_page = self.client.get(link[1])
        self.assertEqual(studies_page.context["state"], "all")
        self.assertEqual(studies_page.context["lab_name"], self.lab.name)
        self.assertIn(self.study, studies_page.context["object_list"])
        self.assertNotIn(other_study, studies_page.context["object_list"])

    # Lab detail view: cannot see as participant
    def testCanGetLabDetailViewAsParticipant(self):
        self.client.force_login(self.participant)
        page = self.client.get(self.lab_detail_url)
        self.assertEqual(
            page.status_code, 403, "Participant is able to view exp lab detail page!"
        )

    # Lab members view: cannot see as researcher not in lab
    def testCannotGetLabMembersViewAsUnaffiliatedResearcher(self):
        self.client.force_login(self.researcher_outside_lab)
        page = self.client.get(self.lab_members_url)
        self.assertEqual(
            page.status_code, 403, "Unaffiliated researcher is able to view lab members"
        )

    # Lab members view: can see as researcher in lab.
    def testCanGetLabMembersViewAsLabResearcher(self):
        self.client.force_login(self.researcher)
        page = self.client.get(self.lab_members_url)
        self.assertEqual(
            page.status_code, 200, "Unable to get lab members view as lab researcher"
        )
        self.assertTemplateUsed(
            page,
            "studies/lab_member_list.html",
            "Incorrect template used for displaying lab member page",
        )
        # note - can use page.context_data too!
        self.assertIn("Alice", page.rendered_content)
        self.assertIn("Candice", page.rendered_content)
        self.assertNotIn("Bobbington", page.rendered_content)

    # Lab members view: cannot post as researcher in lab w/o manage perms
    def testPostLabMembersViewIncorrectPerms(self):
        self.client.force_login(self.researcher)
        post_data = {
            "user_action": "make_member",
            "user_id": self.researcher_outside_lab.pk,
        }
        page = self.client.post(self.lab_members_url, post_data)
        self.assertEqual(
            page.status_code,
            403,
            "Researcher able to add new lab member without permissions",
        )

    # Lab members view: can add new researcher w/ appropriate perms
    def testAddNewLabMemberWithCorrectPerms(self):
        self.client.force_login(self.researcher)
        assign_perm(
            LabPermission.MANAGE_LAB_RESEARCHERS.codename, self.researcher, self.lab
        )
        post_data = {
            "user_action": "make_guest",
            "user_id": self.researcher_outside_lab.pk,
        }
        page = self.client.post(self.lab_members_url, post_data)
        self.assertEqual(
            page.status_code,
            302,
            "Researcher unable to add new lab member despite correct permissions",
        )
        self.assertRedirects(page, self.lab_members_url)
        self.assertIn(
            self.lab,
            self.researcher_outside_lab.labs.all(),
            "Researcher not successfully added to lab",
        )
        self.assertIn(self.researcher_outside_lab, self.lab.guest_group.user_set.all())

    # Lab members view: can remove researcher w/ appropriate perms
    def testRemoveLabMemberWithCorrectPerms(self):
        self.client.force_login(self.researcher)
        assign_perm(
            LabPermission.MANAGE_LAB_RESEARCHERS.codename, self.researcher, self.lab
        )
        post_data = {
            "user_action": "remove_researcher",
            "user_id": self.researcher_in_lab.pk,
        }
        page = self.client.post(self.lab_members_url, post_data)
        self.assertEqual(
            page.status_code,
            302,
            "Researcher unable to remove lab member despite correct permissions",
        )
        self.assertRedirects(page, self.lab_members_url)
        self.assertNotIn(self.lab, self.researcher_in_lab.labs.all())
        self.assertNotIn(
            self.researcher_in_lab,
            self.lab.member_group.user_set.all(),
            "Researcher removed from lab but not from associated member group",
        )
        self.assertNotIn(
            self.researcher_in_lab,
            self.study.researcher_group.user_set.all(),
            "Researcher removed from lab but not from associated study group",
        )

    # Lab list view: can see as researcher
    def testCanGetLabListViewAsResearcher(self):
        self.client.force_login(self.researcher)
        page = self.client.get(self.lab_list_url)
        self.assertEqual(
            page.status_code, 200, "Unable to get lab list view as researcher"
        )
        self.assertTemplateUsed(
            page,
            "studies/lab_list.html",
            "Incorrect template used for displaying lab list page",
        )

    # Lab list view: cannot see as participant
    def testCanGetLabListViewAsParticipant(self):
        self.client.force_login(self.participant)
        page = self.client.get(self.lab_list_url)
        self.assertEqual(
            page.status_code, 403, "Participant is able to view exp lab list page!"
        )

    # Lab update view: cannot get as researcher w/o edit perms
    def testGetLabUpdateViewIncorrectPerms(self):
        assign_perm(
            LabPermission.MANAGE_LAB_RESEARCHERS.codename, self.researcher, self.lab
        )
        self.client.force_login(self.researcher)
        page = self.client.get(self.lab_update_url)
        self.assertEqual(
            page.status_code,
            403,
            "Researcher able to access lab update view without permissions",
        )

    # Lab update view: can get as researcher w/ edit perms
    def testGetLabUpdateViewCorrectPerms(self):
        assign_perm(LabPermission.EDIT_LAB_METADATA.codename, self.researcher, self.lab)
        self.client.force_login(self.researcher)
        page = self.client.get(self.lab_update_url)
        self.assertEqual(
            page.status_code,
            200,
            "Researcher not able to access lab update view despite permissions",
        )
        self.assertFalse(
            page.context["lab_is_locked"],
            "Lab that is not approved to test is locked for editing",
        )
        self.assertFalse(
            any(field.disabled for field in page.context["form"].fields.values()),
            "Fields disabled for a lab that is not approved to test",
        )
        self.assertNotContains(page, "This lab is approved to run studies on CHS")

    # Lab update view: cannot post as researcher w/o edit perms
    def testPostLabUpdateViewIncorrectPerms(self):
        assign_perm(
            LabPermission.MANAGE_LAB_RESEARCHERS.codename, self.researcher, self.lab
        )
        self.client.force_login(self.researcher)
        post_data = {
            "name": "New lab",
            "principal_investigator_name": "Jane Smith",
            "institution": "New institution",
            "contact_email": "abc@def.org",
            "contact_phone": "(123) 456-7890",
            "lab_website": "https://mit.edu",
            "description": "ABCDEFG",
            "irb_contact_info": "how to reach the IRB",
        }
        page = self.client.post(self.lab_update_url, post_data)
        self.assertEqual(
            page.status_code,
            403,
            "Researcher able to edit lab metadata without permissions",
        )
        updated_lab = Lab.objects.get(pk=self.lab.pk)
        self.assertEqual(updated_lab.institution, "MIT")

    # Lab update view: can post as researcher w/ edit perms
    def testPostLabUpdateViewCorrectPerms(self):
        assign_perm(LabPermission.EDIT_LAB_METADATA.codename, self.researcher, self.lab)
        self.client.force_login(self.researcher)
        post_data = {
            "name": "New lab",
            "principal_investigator_name": "Jane Smith",
            "institution": "New institution",
            "contact_email": "abc@def.org",
            "contact_phone": "(123) 456-7890",
            "lab_website": "https://mit.edu",
            "description": "ABCDEFG",
            "irb_contact_info": "how to reach the IRB",
            "slug": "new-lab",
        }
        page = self.client.post(self.lab_update_url, post_data)
        self.assertEqual(
            page.status_code,
            302,
            "Researcher unable to edit lab metadata despite permissions",
        )
        updated_lab = Lab.objects.get(pk=self.lab.pk)
        self.assertEqual(updated_lab.institution, "New institution")

    # Lab update view: cannot update approved_to_test
    def testPostLabUpdateViewEditApproval(self):
        assign_perm(LabPermission.EDIT_LAB_METADATA.codename, self.researcher, self.lab)
        self.client.force_login(self.researcher)
        post_data = {
            "name": "New lab",
            "principal_investigator_name": "Jane Smith",
            "institution": "New institution",
            "contact_email": "abc@def.org",
            "contact_phone": "(123) 456-7890",
            "lab_website": "https://mit.edu",
            "description": "ABCDEFG",
            "irb_contact_info": "how to reach the IRB",
            "approved_to_test": True,
        }
        self.client.post(self.lab_update_url, post_data)
        updated_lab = Lab.objects.get(pk=self.lab.pk)
        self.assertFalse(
            updated_lab.approved_to_test,
            "Researcher approved lab to test without permission",
        )

    # Lab update view: can update approved_to_test as admin
    def testPostLabUpdateViewEditApprovalAsAdmin(self):
        assign_perm(LabPermission.EDIT_LAB_APPROVAL.prefixed_codename, self.researcher)
        assign_perm(LabPermission.EDIT_LAB_METADATA.prefixed_codename, self.researcher)
        self.client.force_login(self.researcher)
        post_data = {
            "name": "New lab",
            "principal_investigator_name": "Jane Smith",
            "institution": "New institution",
            "contact_email": "abc@def.org",
            "contact_phone": "(123) 456-7890",
            "lab_website": "https://mit.edu",
            "description": "ABCDEFG",
            "irb_contact_info": "how to reach the IRB",
            "approved_to_test": True,
            "slug": "new-lab",
        }
        page = self.client.post(self.lab_update_url, post_data)
        updated_lab = Lab.objects.get(pk=self.lab.pk)
        self.assertEqual(page.status_code, 302)
        self.assertTrue(
            updated_lab.approved_to_test,
            "Researcher could not approve lab to test despite permission",
        )

    # Lab update view: form is locked/read-only once lab is approved to test
    def testGetLabUpdateViewApprovedLab(self):
        Lab.objects.filter(pk=self.lab.pk).update(approved_to_test=True)
        assign_perm(LabPermission.EDIT_LAB_METADATA.codename, self.researcher, self.lab)
        self.client.force_login(self.researcher)
        page = self.client.get(self.lab_update_url)
        self.assertEqual(page.status_code, 200)
        self.assertTrue(
            page.context["lab_is_locked"],
            "Approved lab not marked as locked for researcher",
        )
        self.assertTrue(
            all(field.disabled for field in page.context["form"].fields.values()),
            "Fields are still editable for a lab that is approved to test",
        )
        self.assertContains(page, "This lab is approved to run studies on CHS")
        self.assertContains(page, 'disabled="disabled"')

    # Lab update view: admins can still edit an approved lab
    def testGetLabUpdateViewApprovedLabAsAdmin(self):
        Lab.objects.filter(pk=self.lab.pk).update(approved_to_test=True)
        assign_perm(LabPermission.EDIT_LAB_APPROVAL.prefixed_codename, self.researcher)
        assign_perm(LabPermission.EDIT_LAB_METADATA.prefixed_codename, self.researcher)
        self.client.force_login(self.researcher)
        page = self.client.get(self.lab_update_url)
        self.assertEqual(page.status_code, 200)
        self.assertFalse(
            page.context["lab_is_locked"],
            "Approved lab locked for admin who can edit lab approval",
        )
        self.assertFalse(
            any(field.disabled for field in page.context["form"].fields.values()),
            "Fields disabled for admin who can edit lab approval",
        )

    # Lab update view: cannot post changes to a lab that is approved to test
    def testPostLabUpdateViewApprovedLab(self):
        Lab.objects.filter(pk=self.lab.pk).update(approved_to_test=True)
        assign_perm(LabPermission.EDIT_LAB_METADATA.codename, self.researcher, self.lab)
        self.client.force_login(self.researcher)
        post_data = {
            "name": "New lab",
            "principal_investigator_name": "Jane Smith",
            "institution": "New institution",
            "contact_email": "abc@def.org",
            "contact_phone": "(123) 456-7890",
            "lab_website": "https://mit.edu",
            "description": "ABCDEFG",
            "irb_contact_info": "how to reach the IRB",
            "slug": "new-lab",
        }
        page = self.client.post(self.lab_update_url, post_data)
        self.assertEqual(page.status_code, 302)
        updated_lab = Lab.objects.get(pk=self.lab.pk)
        self.assertEqual(
            updated_lab.institution,
            "MIT",
            "Researcher able to edit lab metadata after lab was approved to test",
        )

    # Lab update view: admins can post changes to a lab that is approved to test
    def testPostLabUpdateViewApprovedLabAsAdmin(self):
        Lab.objects.filter(pk=self.lab.pk).update(approved_to_test=True)
        assign_perm(LabPermission.EDIT_LAB_APPROVAL.prefixed_codename, self.researcher)
        assign_perm(LabPermission.EDIT_LAB_METADATA.prefixed_codename, self.researcher)
        self.client.force_login(self.researcher)
        post_data = {
            "name": "New lab",
            "principal_investigator_name": "Jane Smith",
            "institution": "New institution",
            "contact_email": "abc@def.org",
            "contact_phone": "(123) 456-7890",
            "lab_website": "https://mit.edu",
            "description": "ABCDEFG",
            "irb_contact_info": "how to reach the IRB",
            "approved_to_test": True,
            "slug": "new-lab",
        }
        page = self.client.post(self.lab_update_url, post_data)
        self.assertEqual(page.status_code, 302)
        updated_lab = Lab.objects.get(pk=self.lab.pk)
        self.assertEqual(
            updated_lab.institution,
            "New institution",
            "Admin unable to edit lab metadata for a lab approved to test",
        )

    # Lab update view: form unlocks again if approval is removed
    def testLabUpdateViewUnlockedWhenApprovalRemoved(self):
        assign_perm(LabPermission.EDIT_LAB_METADATA.codename, self.researcher, self.lab)
        self.client.force_login(self.researcher)

        Lab.objects.filter(pk=self.lab.pk).update(approved_to_test=True)
        page = self.client.get(self.lab_update_url)
        self.assertTrue(page.context["lab_is_locked"])

        Lab.objects.filter(pk=self.lab.pk).update(approved_to_test=False)
        page = self.client.get(self.lab_update_url)
        self.assertFalse(
            page.context["lab_is_locked"],
            "Lab still locked after approval to test was removed",
        )
        self.assertFalse(
            any(field.disabled for field in page.context["form"].fields.values()),
            "Fields still disabled after approval to test was removed",
        )

        post_data = {
            "name": "New lab",
            "principal_investigator_name": "Jane Smith",
            "institution": "New institution",
            "contact_email": "abc@def.org",
            "contact_phone": "(123) 456-7890",
            "lab_website": "https://mit.edu",
            "description": "ABCDEFG",
            "irb_contact_info": "how to reach the IRB",
            "slug": "new-lab",
        }
        page = self.client.post(self.lab_update_url, post_data)
        self.assertEqual(page.status_code, 302)
        updated_lab = Lab.objects.get(pk=self.lab.pk)
        self.assertEqual(
            updated_lab.institution,
            "New institution",
            "Researcher unable to edit lab after approval to test was removed",
        )

    # Lab membership request: can make as researcher
    def testRequestLabMembershipAsResearcher(self):
        self.client.force_login(self.researcher)
        page = self.client.post(self.lab2_request_url, {})
        self.assertEqual(
            page.status_code, 302, "Unable to request lab membership as researcher"
        )
        self.assertIn(self.researcher, self.lab2.requested_researchers.all())
        self.assertNotIn(self.researcher, self.lab2.researchers.all())

    # Lab membership request: cannot make as participant
    def testRequestLabMembershipAsParticipant(self):
        self.client.force_login(self.participant)
        page = self.client.post(self.lab2_request_url, {})
        self.assertEqual(
            page.status_code, 403, "Participant is able to request lab membership!"
        )
