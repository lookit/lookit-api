from http import HTTPStatus
from unittest import mock

from django.contrib.admin.sites import site
from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase
from django.urls import reverse

from accounting import services
from accounting.models import EntryType, GrantType, LedgerEntry, Lot, StudyScope, Unit
from accounting.tests import make_deficit, make_lab, make_study
from accounts.models import GoogleAuthenticatorTOTP, User
from accounts.tests.test_accounts import Force2FAClient
from studies.models import Lab


class AccountingAdminTestCase(TestCase):
    def setUp(self):
        self.client = Force2FAClient()
        self.admin_user = User.objects.create_superuser("accounting-admin", "pw")
        GoogleAuthenticatorTOTP.objects.create(user=self.admin_user, activated=True)
        self.client.force_login(self.admin_user)
        self.lab = make_lab()
        self.study = make_study(self.lab)

    def add_data(self, **overrides):
        data = {
            "lab": self.lab.pk,
            "unit": Unit.POINT,
            "study": "",
            "grant_type": GrantType.TOP_UP,
            "study_scope": StudyScope.ANY,
            "amount_granted": 500,
            "points_per_credit": "",
            "granted_at_0": "2026-10-01",
            "granted_at_1": "09:00:00",
            "expires_at_0": "2027-10-01",
            "expires_at_1": "09:00:00",
            "consumption_priority": 0,
            "notes": "Invoice 42",
        }
        data.update(overrides)
        return data

    def test_add_grant_writes_ledger(self):
        response = self.client.post(
            reverse("admin:accounting_lot_add"), self.add_data()
        )
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

        lot = Lot.objects.get()
        self.assertEqual(lot.amount_remaining, 500)
        self.assertEqual(lot.created_by, self.admin_user)
        tx = lot.entries.get()
        self.assertEqual(tx.entry_type, EntryType.GRANT)
        self.assertEqual(tx.amount, 500)
        self.assertEqual(tx.created_by, self.admin_user)

    def test_add_grant_settles_deficit(self):
        deficit = make_deficit(self.lab, Unit.STUDY_CREDIT, 1)
        self.client.post(
            reverse("admin:accounting_lot_add"),
            self.add_data(
                unit=Unit.STUDY_CREDIT,
                grant_type=GrantType.COMPLIMENTARY,
                amount_granted=3,
                points_per_credit=200,
                granted_at_0="2026-01-01",
                expires_at_0="",
                expires_at_1="",
            ),
        )
        deficit.refresh_from_db()
        self.assertEqual(deficit.amount_remaining, 0)
        self.assertEqual(services.lab_balance(self.lab, Unit.STUDY_CREDIT), 2)

    def test_add_credit_with_scope_and_points_per_credit(self):
        response = self.client.post(
            reverse("admin:accounting_lot_add"),
            self.add_data(
                unit=Unit.STUDY_CREDIT,
                grant_type=GrantType.STUDY_LICENSE,
                amount_granted=1,
                study_scope=StudyScope.EXTERNAL_ONLY,
                points_per_credit=100,
            ),
        )
        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        lot = Lot.objects.get()
        self.assertEqual(lot.study_scope, StudyScope.EXTERNAL_ONLY)
        self.assertEqual(lot.points_per_credit, 100)

    def test_add_credit_without_points_per_credit_shows_error(self):
        response = self.client.post(
            reverse("admin:accounting_lot_add"),
            self.add_data(
                unit=Unit.STUDY_CREDIT,
                grant_type=GrantType.STUDY_LICENSE,
                amount_granted=1,
            ),
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("points_per_credit", response.context["adminform"].form.errors)
        self.assertFalse(Lot.objects.exists())

    def test_add_points_with_points_per_credit_shows_error(self):
        response = self.client.post(
            reverse("admin:accounting_lot_add"), self.add_data(points_per_credit=100)
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("points_per_credit", response.context["adminform"].form.errors)
        self.assertFalse(Lot.objects.exists())

    def test_add_credit_with_study_shows_error(self):
        response = self.client.post(
            reverse("admin:accounting_lot_add"),
            self.add_data(
                unit=Unit.STUDY_CREDIT,
                grant_type=GrantType.STUDY_LICENSE,
                study=self.study.pk,
            ),
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("study", response.context["adminform"].form.errors)
        self.assertFalse(Lot.objects.exists())

    def test_add_credits_as_top_up_shows_error(self):
        response = self.client.post(
            reverse("admin:accounting_lot_add"),
            self.add_data(
                unit=Unit.STUDY_CREDIT, amount_granted=1, points_per_credit=200
            ),
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("grant_type", response.context["adminform"].form.errors)
        self.assertFalse(Lot.objects.exists())

    def test_add_points_as_single_study_license_shows_error(self):
        response = self.client.post(
            reverse("admin:accounting_lot_add"),
            self.add_data(grant_type=GrantType.STUDY_LICENSE),
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("grant_type", response.context["adminform"].form.errors)
        self.assertFalse(Lot.objects.exists())

    def test_add_zero_amount_shows_error(self):
        response = self.client.post(
            reverse("admin:accounting_lot_add"), self.add_data(amount_granted=0)
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("amount_granted", response.context["adminform"].form.errors)
        self.assertFalse(Lot.objects.exists())

    def test_deficit_not_offered(self):
        response = self.client.get(reverse("admin:accounting_lot_add"))
        choices = dict(response.context["adminform"].form.fields["grant_type"].choices)
        self.assertNotIn(GrantType.DEFICIT, choices)
        self.assertIn(GrantType.STUDY_ALLOWANCE, choices)

    def test_change_only_touches_editable_fields(self):
        lot = services.grant(self.lab, 10, Unit.POINT, GrantType.TOP_UP)
        url = reverse("admin:accounting_lot_change", args=[lot.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        form_fields = set(response.context["adminform"].form.fields)
        self.assertEqual(form_fields, {"expires_at", "consumption_priority", "notes"})

        response = self.client.post(
            url,
            {
                "expires_at_0": "2030-01-01",
                "expires_at_1": "00:00:00",
                "consumption_priority": -5,
                "notes": "Promo",
                # Read-only fields are ignored even if posted.
                "amount_granted": 9999,
                "unit": Unit.STUDY_CREDIT,
            },
        )
        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        lot.refresh_from_db()
        self.assertEqual(lot.consumption_priority, -5)
        self.assertEqual(lot.notes, "Promo")
        self.assertEqual(lot.amount_granted, 10)
        self.assertEqual(lot.unit, Unit.POINT)

    def test_list_filters_only_offer_studies_and_labs_with_lots(self):
        allowance = services.grant(
            self.lab, 10, Unit.POINT, GrantType.STUDY_ALLOWANCE, study=self.study
        )
        other_lab = make_lab()
        services.grant(other_lab, 5, Unit.POINT, GrantType.TOP_UP)
        # Neither of these has a lot, so neither should be offered as a filter.
        unused_lab = make_lab()
        unused_study = make_study(unused_lab)

        def choices(url, field):
            response = self.client.get(url)
            spec = next(
                spec
                for spec in response.context["cl"].filter_specs
                if getattr(spec, "field_path", None) == field
            )
            return {pk for pk, _ in spec.lookup_choices}

        lots_url = reverse("admin:accounting_lot_changelist")
        self.assertEqual(choices(lots_url, "study"), {self.study.pk})
        self.assertNotIn(unused_study.pk, choices(lots_url, "study"))
        self.assertEqual(choices(lots_url, "lab"), {self.lab.pk, other_lab.pk})

        entries_url = reverse("admin:accounting_ledgerentry_changelist")
        self.assertEqual(choices(entries_url, "lab"), {self.lab.pk, other_lab.pk})

        response = self.client.get(lots_url, {"study__id__exact": self.study.pk})
        self.assertEqual(list(response.context["cl"].result_list), [allowance])

    def test_list_views_render(self):
        services.grant(
            self.lab, 10, Unit.POINT, GrantType.STUDY_ALLOWANCE, study=self.study
        )
        services.grant(
            self.lab,
            1,
            Unit.STUDY_CREDIT,
            GrantType.COMPLIMENTARY,
            points_per_credit=200,
        )
        for name in ("accounting_lot", "accounting_ledgerentry"):
            with self.subTest(name=name):
                url = reverse(f"admin:{name}_changelist")
                self.assertEqual(self.client.get(url).status_code, HTTPStatus.OK)
                self.assertEqual(
                    self.client.get(url, {"unit": Unit.STUDY_CREDIT}).status_code,
                    HTTPStatus.OK,
                )
                self.assertEqual(
                    self.client.get(url, {"q": self.lab.name}).status_code,
                    HTTPStatus.OK,
                )

    def test_ledger_entry_admin_is_read_only(self):
        services.grant(self.lab, 10, Unit.POINT, GrantType.TOP_UP)
        tx = LedgerEntry.objects.get()
        model_admin = site._registry[LedgerEntry]
        request = RequestFactory().get("/")
        request.user = self.admin_user
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))
        self.assertFalse(model_admin.has_change_permission(request, tx))
        self.assertFalse(model_admin.has_delete_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request, tx))

        self.assertEqual(
            self.client.get(reverse("admin:accounting_ledgerentry_add")).status_code,
            HTTPStatus.FORBIDDEN,
        )
        change_url = reverse("admin:accounting_ledgerentry_change", args=[tx.pk])
        self.assertEqual(self.client.get(change_url).status_code, HTTPStatus.OK)
        self.client.post(change_url, {"memo": "edited", "amount": 99})
        delete_url = reverse("admin:accounting_ledgerentry_delete", args=[tx.pk])
        self.assertEqual(
            self.client.post(delete_url, {"post": "yes"}).status_code,
            HTTPStatus.FORBIDDEN,
        )
        tx = LedgerEntry.objects.get()
        self.assertEqual((tx.amount, tx.memo), (10, ""))

    def test_grant_admin_cannot_delete(self):
        lot = services.grant(self.lab, 10, Unit.POINT, GrantType.TOP_UP)
        model_admin = site._registry[Lot]
        request = RequestFactory().get("/")
        request.user = self.admin_user
        self.assertTrue(model_admin.has_add_permission(request))
        self.assertTrue(model_admin.has_change_permission(request, lot))
        self.assertFalse(model_admin.has_delete_permission(request, lot))


class GrantLotsToLabsActionTestCase(TestCase):
    """The Lab admin action that grants the same lot to every selected lab."""

    def setUp(self):
        self.client = Force2FAClient()
        self.admin_user = User.objects.create_superuser("batch-admin", "pw")
        GoogleAuthenticatorTOTP.objects.create(user=self.admin_user, activated=True)
        self.client.force_login(self.admin_user)
        self.labs = [make_lab(name=f"Lab {i}") for i in range(3)]
        self.url = reverse("admin:studies_lab_changelist")

    def post(self, step=None, labs=None, **overrides):
        data = {
            "action": "grant_lots",
            "_selected_action": [lab.pk for lab in labs or self.labs],
        }
        if step is not None:
            data.update(
                {
                    "_grant_step": step,
                    "unit": Unit.POINT,
                    "grant_type": GrantType.TOP_UP,
                    "study_scope": StudyScope.ANY,
                    "amount_granted": 500,
                    "points_per_credit": "",
                    "granted_at_0": "2026-10-01",
                    "granted_at_1": "09:00:00",
                    "expires_at_0": "2027-10-01",
                    "expires_at_1": "09:00:00",
                    "consumption_priority": 3,
                    "notes": "Pilot programme",
                }
            )
            data.update(overrides)
        return self.client.post(self.url, data)

    def test_action_shows_form_without_lab_or_study(self):
        response = self.post()
        self.assertEqual(response.status_code, HTTPStatus.OK)
        form = response.context["form"]
        self.assertNotIn("lab", form.fields)
        self.assertNotIn("study", form.fields)
        self.assertEqual(response.context["labs"], self.labs)
        choices = dict(form.fields["grant_type"].choices)
        self.assertNotIn(GrantType.STUDY_ALLOWANCE, choices)
        self.assertNotIn(GrantType.DEFICIT, choices)
        self.assertIn(GrantType.TOP_UP, choices)
        self.assertIn(GrantType.STUDY_LICENSE, choices)
        # Styled like the Add lot form: admin form CSS, date widgets, aligned fieldset.
        self.assertContains(response, "admin/css/forms.css")
        self.assertContains(response, "admin/js/admin/DateTimeShortcuts.js")
        self.assertContains(response, 'class="module aligned')
        self.assertContains(response, "field-amount_granted")
        self.assertContains(response, 'class="closelink"')

    def test_review_saves_nothing(self):
        response = self.post("review")
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertTrue(response.context["confirming"])
        self.assertFalse(Lot.objects.exists())
        # The details are shown read-only, as on a saved lot's admin page.
        self.assertContains(response, '<div class="readonly">Pilot programme</div>')
        self.assertContains(
            response, f'<div class="readonly">{GrantType.TOP_UP.label}</div>'
        )
        self.assertContains(response, 'type="hidden" name="amount_granted"')
        self.assertNotContains(response, 'type="number" name="amount_granted"')

    def test_edit_returns_to_form(self):
        response = self.post("edit")
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertFalse(response.context["confirming"])
        self.assertEqual(response.context["form"]["notes"].value(), "Pilot programme")
        self.assertFalse(Lot.objects.exists())

    def test_confirm_grants_one_lot_per_lab(self):
        response = self.post("confirm")
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

        lots = Lot.objects.order_by("lab__name")
        self.assertEqual([lot.lab for lot in lots], self.labs)
        for lot in lots:
            self.assertEqual(lot.amount_remaining, 500)
            self.assertEqual(lot.consumption_priority, 3)
            self.assertEqual(lot.notes, "Pilot programme")
            self.assertEqual(lot.created_by, self.admin_user)
            self.assertEqual(lot.entries.get().entry_type, EntryType.GRANT)
        ids = ",".join(str(lot.pk) for lot in Lot.objects.order_by("lab__name"))
        self.assertIn(f"id__in={ids}", response["Location"])

    def test_confirm_settles_each_labs_deficit(self):
        deficit = make_deficit(self.labs[0], Unit.STUDY_CREDIT, 1)
        self.post(
            "confirm",
            unit=Unit.STUDY_CREDIT,
            grant_type=GrantType.COMPLIMENTARY,
            amount_granted=2,
            points_per_credit=200,
            granted_at_0="2026-01-01",
            expires_at_0="",
            expires_at_1="",
        )
        deficit.refresh_from_db()
        self.assertEqual(deficit.amount_remaining, 0)
        self.assertEqual(services.lab_balance(self.labs[0], Unit.STUDY_CREDIT), 1)
        self.assertEqual(services.lab_balance(self.labs[1], Unit.STUDY_CREDIT), 2)

    def test_invalid_form_shows_errors_and_saves_nothing(self):
        response = self.post(
            "confirm",
            unit=Unit.STUDY_CREDIT,
            grant_type=GrantType.STUDY_LICENSE,
            amount_granted=1,
        )
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("points_per_credit", response.context["form"].errors)
        self.assertFalse(Lot.objects.exists())

    def test_study_allowance_rejected(self):
        response = self.post("confirm", grant_type=GrantType.STUDY_ALLOWANCE)
        self.assertIn("grant_type", response.context["form"].errors)
        self.assertFalse(Lot.objects.exists())

    def test_failure_for_one_lab_grants_nothing(self):
        real_grant = services.grant

        def fail_on_last_lab(lab, *args, **kwargs):
            if lab == self.labs[-1]:
                raise ValueError("Boom.")
            return real_grant(lab, *args, **kwargs)

        with mock.patch.object(services, "grant", side_effect=fail_on_last_lab):
            response = self.post("confirm")
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertIn("Lab 2: Boom.", str(response.context["form"].non_field_errors()))
        self.assertFalse(Lot.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())

    def test_action_requires_add_lot_permission(self):
        staff = User.objects.create_user("staff", "pw")
        staff.is_staff = True
        staff.save()
        staff.user_permissions.add(Permission.objects.get(codename="view_lab"))
        GoogleAuthenticatorTOTP.objects.create(user=staff, activated=True)
        # A fresh client: logging in over another user's session flushes its 2FA flag.
        self.client = Force2FAClient()
        self.client.force_login(staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, HTTPStatus.OK)
        lab_admin = site._registry[Lab]
        self.assertNotIn("grant_lots", lab_admin.get_actions(response.wsgi_request))

        self.post("confirm")
        self.assertFalse(Lot.objects.exists())
