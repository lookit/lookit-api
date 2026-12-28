import operator
from functools import reduce

from django.contrib import messages
from django.contrib.auth.mixins import UserPassesTestMixin
from django.contrib.auth.models import Group
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, reverse
from django.utils import timezone
from django.views import generic
from django.views.generic.detail import SingleObjectMixin

from accounting import services as accounting
from accounting.models import Lot, StudyScope, Unit
from accounts.models import User
from exp.mixins.paginator_mixin import PaginatorMixin
from exp.views.mixins import ResearcherLoginRequiredMixin, SingleObjectFetchProtocol
from project import settings
from studies.forms import LabApprovalForm, LabForm
from studies.helpers import send_mail
from studies.models import Lab, Study
from studies.permissions import LabPermission, SiteAdminGroup, StudyPermission


def can_edit_lab(user, lab) -> bool:
    """Whether ``user`` has permission to edit the lab's details."""
    return user.has_perm(
        LabPermission.EDIT_LAB_METADATA.codename, lab
    ) or user.has_perm(LabPermission.EDIT_LAB_METADATA.prefixed_codename)


def can_see_lab_researchers(user, lab) -> bool:
    """Whether ``user`` can see the lab's members: they are one, or have permission."""
    return (
        lab in user.labs.all()
        or user.has_perm(LabPermission.READ_LAB_RESEARCHERS.codename, lab)
        or user.has_perm(LabPermission.READ_LAB_RESEARCHERS.prefixed_codename)
    )


class LabNavTabsMixin:
    """
    Adds the permission flags that studies/_lab_nav_tabs.html needs to decide which of
    a lab's pages to link to. For single-object views of a Lab.
    """

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        lab = self.get_object()
        context["can_edit_lab"] = can_edit_lab(user, lab)
        context["can_see_lab_researchers"] = can_see_lab_researchers(user, lab)
        return context


class LabDetailView(
    ResearcherLoginRequiredMixin,
    UserPassesTestMixin,
    LabNavTabsMixin,
    SingleObjectFetchProtocol[Lab],
    generic.DetailView,
):
    """
    LabDetailView shows information about a lab and provides links to request to join,
    update metadata, and view/manage researchers.
    """

    queryset = Lab.objects.all()
    template_name = "studies/lab_detail.html"
    model = Lab
    raise_exception = True

    def user_can_see_lab(self):
        """Allow viewing any lab as a researcher."""
        user = self.request.user
        return user.is_researcher

        # Also considered allowing only labs you're in or that are approved to test, but suspect
        # that people will want to start setting up (adding researchers, creating studies) ahead of being
        # able to actually test.
        # lab = self.get_object()
        # return (
        #     user.labs.filter(id=lab.pk).exists()
        #     or user.requested_labs.filter(id=lab.pk).exists()
        #     or lab.approved_to_test
        #     or user in LOOKIT_ADMIN_GROUP.user_set.all() # replace with specific perm
        # )

    test_func = user_can_see_lab

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        lab = self.get_object()
        context["in_this_lab"] = lab in user.labs.all()
        context["requested_this_lab"] = user.requested_labs.filter(
            pk=self.object.pk
        ).exists()
        context["custom_url"] = self.request.build_absolute_uri(
            reverse("web:lab-studies-list", args=[lab.slug])
        )
        context["can_see_usage"] = context["in_this_lab"] or user.is_superuser
        if context["can_see_usage"]:
            now = timezone.now()
            license_lot = accounting.current_license_lot(lab, at=now)
            context["license_description"] = (
                accounting.describe_license(license_lot) if license_lot else None
            )
            context["support_contact"] = accounting.SUPPORT_CONTACT
            context["ledger_balances"] = self.get_ledger_balances(lab, at=now)
            context["lab_stats"] = lab.get_response_stats()
        return context

    def get_ledger_balances(self, lab, *, at):
        """The lab's point and study-credit balances, for its members and superusers.

        Points are split into the lab's unassigned points and each study's allowance,
        since a study can only spend its own (accounting spec D10). Study credits are
        grouped by how many points each credit gives a study when it is approved.

        Unassigned points and study credits are also grouped by the types of study they
        can be used for, since a lab can hold some that a given study can't use. Each group
        has the ``scope_suffix`` that says so, which is empty if there is no limit.

        Not every lab member can see every study in the lab. Points on studies this user
        can't open are added up in ``points_other_studies`` (None if there are no such
        studies), and scheduled lots for them have ``can_see_study`` False, so that the
        page doesn't name them.

        Balances are as of ``at``: a lot granted for a later date, such as a later month of
        a fee waiver (P26), is listed as scheduled and is not in any total until then.

        An unlimited credit lot is never shown as a number (P26): its balance is minus
        the studies it holds. It is left out of the per-points rows and the total, which
        count finite credits, and each active one gets its own "Unlimited" row.
        """
        user = self.request.user

        def can_see(study):
            return user.has_study_perms(StudyPermission.READ_STUDY_DETAILS, study)

        scope_order = StudyScope.values

        credit_counts = {}
        for lot in accounting.lot_balances(lab, Unit.STUDY_CREDIT, at=at):
            if lot.is_unlimited:
                continue
            # The credit deficit lot has no points_per_credit; it only affects the total.
            if lot.points_per_credit is not None and lot.balance:
                key = (-lot.points_per_credit, scope_order.index(lot.study_scope))
                credit_counts[key] = credit_counts.get(key, 0) + lot.balance
        unassigned = {}
        by_study = {}
        for lot in accounting.lot_balances(lab, Unit.POINT, at=at).select_related(
            "study"
        ):
            if lot.study is None:
                key = scope_order.index(lot.study_scope)
                unassigned[key] = unassigned.get(key, 0) + lot.balance
            else:
                by_study[lot.study] = by_study.get(lot.study, 0) + lot.balance
        visible = {study for study in by_study if can_see(study)}
        hidden = [
            balance for study, balance in by_study.items() if study not in visible
        ]
        return {
            "study_credits": accounting.lab_balance(lab, Unit.STUDY_CREDIT, at=at),
            "study_credits_by_points": [
                (-points, accounting.scope_suffix(scope_order[scope]), count)
                for (points, scope), count in sorted(credit_counts.items())
            ],
            "study_credits_unlimited": [
                accounting.describe_unlimited_lot(lot)
                for lot in accounting.unlimited_credit_lots(lab, at=at)
            ],
            "points_total": accounting.lab_balance(lab, Unit.POINT, at=at),
            "points_unassigned": [
                (accounting.scope_suffix(scope_order[scope]), balance)
                for scope, balance in sorted(unassigned.items())
                if balance
            ]
            or [("", 0)],
            "points_by_study": sorted(
                ((study, by_study[study]) for study in visible),
                key=lambda item: item[0].name.lower(),
            ),
            "points_other_studies": sum(hidden) if hidden else None,
            # Nothing can be spent from a lot before its granted_at, so what it holds
            # now is what it will hold when it becomes available.
            "scheduled": [
                {
                    "lot": lot,
                    "unlimited": (
                        accounting.describe_unlimited_lot(lot)
                        if lot.is_unlimited
                        else None
                    ),
                    "can_see_study": lot.study is not None and can_see(lot.study),
                }
                for lot in Lot.objects.filter(lab=lab, granted_at__gt=at)
                .select_related("study")
                .order_by("granted_at", "unit", "id")
            ],
        }


class LabMembersView(
    ResearcherLoginRequiredMixin,
    UserPassesTestMixin,
    LabNavTabsMixin,
    SingleObjectFetchProtocol[Lab],
    PaginatorMixin,
    generic.DetailView,
):
    """
    Shows a list of all members of a lab.
    """

    model = Lab
    raise_exception = True
    template_name = "studies/lab_member_list.html"

    def user_can_view_lab_members(self):
        """Allow viewing members for labs you're in, and managing members if specific perms."""
        lab = self.get_object()
        user = self.request.user

        if not user.is_researcher:
            return False

        if self.request.method == "POST":
            return user.has_perm(
                LabPermission.MANAGE_LAB_RESEARCHERS.codename, lab
            ) or user.has_perm(LabPermission.MANAGE_LAB_RESEARCHERS.prefixed_codename)
        else:
            return can_see_lab_researchers(user, lab)

    test_func = user_can_view_lab_members

    def get_lab_members(self, *args, **kwargs):
        """
        Returns paginated list of items for the LabMembersView - handles filtering on match
        and fetches some additional information for display (current perms).
        """
        lab = self.get_object()
        query_dict = self.request.GET
        # List labs that you are part of and labs that are approved to test already
        queryset = lab.researchers.all().union(lab.requested_researchers.all())
        queryset = User.objects.filter(
            Q(id__in=lab.researchers.all().values_list("id"))
            | Q(id__in=lab.requested_researchers.all().values_list("id"))
        )
        match = query_dict.get("match")
        if match:
            queryset = queryset.filter(
                reduce(
                    operator.and_,
                    (
                        Q(given_name__icontains=term)
                        | Q(middle_name__icontains=term)
                        | Q(family_name__icontains=term)
                        for term in match.split()
                    ),
                )
            )
        queryset = queryset.order_by("family_name")
        queryset = self.paginated_queryset(queryset, query_dict.get("page", 1), 20)

        return queryset

    def members_with_group_labels(self, qs):
        return [
            {"user": user, "user_data": {"group_label": self.get_group_label(user)}}
            for user in qs
        ]

    def get_group_label(self, member):
        """
        Returns a label for the highest-level LabGroup a member is in with respect to this lab.
        """
        lab = self.get_object()
        if member in lab.admin_group.user_set.all():
            return "Admin"
        elif member in lab.member_group.user_set.all():
            return "Member"
        elif member in lab.readonly_group.user_set.all():
            return "View"
        elif member in lab.guest_group.user_set.all():
            return "Guest"
        elif member in lab.researchers.all():
            return "No groups"
        elif member in lab.requested_researchers.all():
            return "Requested to join"
        else:
            return "Not in this lab"

    def get_context_data(self, **kwargs):
        """
        Gets the context for the LabMembersView and supplements with lab member info
        """
        context = super().get_context_data(**kwargs)
        context["match"] = self.request.GET.get("match", "")
        context["page"] = self.request.GET.get("page", "1")
        lab = self.get_object()
        context["lab"] = lab
        lab_members = self.get_lab_members()
        context["lab_members"] = self.members_with_group_labels(lab_members)
        context["lab_members_qs"] = lab_members
        context["can_edit"] = self.request.user.has_perm(
            LabPermission.MANAGE_LAB_RESEARCHERS.codename, lab
        ) or self.request.user.has_perm(
            LabPermission.MANAGE_LAB_RESEARCHERS.prefixed_codename
        )
        return context

    def post(self, request, *args, **kwargs):
        """
        Post form for changing researcher permissions.
        """
        retval = super().get(request, *args, **kwargs)
        action = self.request.POST.get("user_action", "")
        if not action:
            return retval
        researcher = get_object_or_404(User, pk=self.request.POST.get("user_id", ""))
        lab = self.get_object()

        # First check we are not trying to remove the only admin
        if (
            action in ["make_guest", "make_member", "remove_researcher"]
            and researcher in lab.admin_group.user_set.all()
            and lab.admin_group.user_set.count() == 1
        ):
            messages.error(
                self.request,
                "Could not change permissions for this researcher. There must be at least one lab admin.",
            )
            return retval

        if action == "make_guest":
            lab.requested_researchers.remove(researcher)
            lab.researchers.add(researcher)
            lab.guest_group.user_set.add(researcher)
            lab.readonly_group.user_set.remove(researcher)
            lab.member_group.user_set.remove(researcher)
            lab.admin_group.user_set.remove(researcher)
            messages.success(
                self.request,
                f"Changed {researcher.get_full_name()} to a guest of {lab.name}.",
            )
            context = {
                "permission": "Guest",
                "lab_id": lab.pk,
                "lab_name": lab.name,
                "researcher_name": researcher.get_short_name(),
            }
            send_mail.delay(
                "notify_researcher_of_lab_permissions",
                f"You are now part of the Lookit lab {lab.name}",
                researcher.username,
                reply_to=[lab.contact_email],
                **context,
            )
        if action == "make_member":
            lab.requested_researchers.remove(researcher)
            lab.researchers.add(researcher)
            lab.guest_group.user_set.remove(researcher)
            lab.readonly_group.user_set.remove(researcher)
            lab.member_group.user_set.add(researcher)
            lab.admin_group.user_set.remove(researcher)
            messages.success(
                self.request,
                f"Changed {researcher.get_full_name()} to have lab member permissions for {lab.name}.",
            )
            context = {
                "permission": "View all studies (you will still need to be added to individual studies to view data)",
                "lab_id": lab.pk,
                "lab_name": lab.name,
                "researcher_name": researcher.get_short_name(),
            }
            send_mail.delay(
                "notify_researcher_of_lab_permissions",
                f"You now have lab member permissions for the Lookit lab {lab.name}",
                researcher.username,
                reply_to=[lab.contact_email],
                **context,
            )
        if action == "make_admin":
            lab.requested_researchers.remove(researcher)
            lab.researchers.add(researcher)
            lab.guest_group.user_set.remove(researcher)
            lab.readonly_group.user_set.remove(researcher)
            lab.member_group.user_set.remove(researcher)
            lab.admin_group.user_set.add(researcher)
            messages.success(
                self.request,
                f"Changed {researcher.get_full_name()} to have admin permissions for {lab.name}.",
            )
            context = {
                "permission": "Admin (view and manage all studies, and manage lab members' permissions). You will still need to be added to individual studies to view data.",
                "lab_id": lab.pk,
                "lab_name": lab.name,
                "researcher_name": researcher.get_short_name(),
            }
            send_mail.delay(
                "notify_researcher_of_lab_permissions",
                f"You are now an admin of the Lookit lab {lab.name}",
                researcher.username,
                reply_to=[lab.contact_email],
                **context,
            )
        if action == "remove_researcher":
            lab.requested_researchers.remove(researcher)
            lab.researchers.remove(researcher)
            lab.guest_group.user_set.remove(researcher)
            lab.readonly_group.user_set.remove(researcher)
            lab.member_group.user_set.remove(researcher)
            lab.admin_group.user_set.remove(researcher)
            # Remove from all lab study groups. Note that this could
            # remove the sole study admin, but we're enforcing that there's at least
            # one lab admin, who could give someone else access.
            for study in Study.objects.filter(lab=lab):
                for gr in study.all_study_groups():
                    gr.user_set.remove(researcher)
                    gr.save()
                study.save()
            messages.success(
                self.request,
                f"Removed {researcher.get_full_name()} from {lab.name} and from all of this lab's studies.",
            )
            context = {
                "permission": "None",
                "lab_id": lab.pk,
                "lab_name": lab.name,
                "researcher_name": researcher.get_short_name(),
            }
            send_mail.delay(
                "notify_researcher_of_lab_permissions",
                f"You have been removed from the Lookit lab {lab.name}",
                researcher.username,
                reply_to=[lab.contact_email],
                **context,
            )
        if action == "reset_password":
            self.send_reset_password_email(researcher)

        return HttpResponseRedirect(
            reverse("exp:lab-members", kwargs={"pk": self.object.id})
        )

    def send_reset_password_email(self, researcher):
        """
        Send reset_password email to researcher./
        """
        context = {
            "researcher_name": researcher.get_short_name(),
            "lab_name": self.get_object().name,
            "login_url": self.login_url,
        }
        subject = "Reset password to login to Lookit"
        send_mail.delay("reset_password", subject, researcher.username, **context)
        messages.success(
            self.request, f"Reset password email sent to {researcher.username}."
        )


class LabUpdateView(
    ResearcherLoginRequiredMixin,
    UserPassesTestMixin,
    LabNavTabsMixin,
    SingleObjectFetchProtocol[Lab],
    generic.UpdateView,
):
    """
    LabUpdateView allows updating lab metadata.

    Once a lab has been approved to test, its metadata is locked: the form is shown
    read-only and changes are rejected on submission. Admins who can edit lab approval
    are exempt so that they can make edits and change approval status.
    """

    template_name = "studies/lab_update.html"
    model = Lab
    raise_exception = True

    def user_can_edit_approval(self):
        return self.request.user.has_perm(
            LabPermission.EDIT_LAB_APPROVAL.prefixed_codename
        )

    def lab_is_locked(self):
        return self.get_object().approved_to_test and not self.user_can_edit_approval()

    def get_form_class(self):
        if self.user_can_edit_approval():
            return LabApprovalForm
        else:
            return LabForm

    def get_form(self, form_class=None):
        """
        Render every field read-only when the lab is locked
        (approved to test is True and user is not an admin).
        """
        form = super().get_form(form_class)
        if self.lab_is_locked():
            for field in form.fields.values():
                field.disabled = True
        return form

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["lab_is_locked"] = self.lab_is_locked()
        return context

    def post(self, request, *args, **kwargs):
        """Reject edits to an approved lab, even if the disabled form is bypassed."""
        if self.lab_is_locked():
            messages.error(
                request,
                "This lab has been approved to run studies on CHS, so its details "
                "can no longer be edited. Please contact CHS staff at "
                "support@childrenhelpingscience.org if you need to make changes.",
            )
            return HttpResponseRedirect(self.get_success_url())
        return super().post(request, *args, **kwargs)

    def user_can_edit_lab(self):
        user = self.request.user
        return user.is_researcher and can_edit_lab(user, self.get_object())

    test_func = user_can_edit_lab

    def get_success_url(self):
        return reverse("exp:lab-detail", kwargs={"pk": self.object.id})


class LabCreateView(
    ResearcherLoginRequiredMixin, UserPassesTestMixin, generic.CreateView
):
    """
    LabCreateView allows creating a new lab.
    """

    object: Lab
    template_name = "studies/lab_create.html"
    form_class = LabForm
    model = Lab
    raise_exception = True

    # This is just duplicating the researcher login requirement; leaving as a
    # placeholder in case we institute requirements beyond that or want to decouple
    # the login form from user permissions in the future
    def user_can_create_lab(self):
        return self.request.user.is_researcher

    test_func = user_can_create_lab

    def get_success_url(self):
        return reverse("exp:lab-detail", kwargs={"pk": self.object.id})

    def notify_admins_of_lab_submission(self):
        email_context = {
            "lab_name": self.object.name,
            "researcher_name": self.request.user.get_short_name(),
            "lab_id": self.object.id,
        }
        send_mail.delay(
            "notify_admins_of_lab_creation",
            "Lab Submission Notification",
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                Group.objects.get(
                    name=SiteAdminGroup.LOOKIT_ADMIN.name
                ).user_set.values_list("username", flat=True)
            ),
            reply_to=[self.request.user.username],
            **email_context,
        )

    def form_valid(self, form):
        """
        Before saving new lab, adds current user to the lab and to the lab's admin group.
        """
        resp = super().form_valid(form)
        lab = self.object
        user = self.request.user
        lab.researchers.add(user)
        user.groups.add(lab.admin_group)
        lab.save()
        messages.success(self.request, "New lab created.")
        self.notify_admins_of_lab_submission()
        return resp


class LabMembershipRequestView(
    ResearcherLoginRequiredMixin,
    UserPassesTestMixin,
    SingleObjectFetchProtocol[Lab],
    SingleObjectMixin,
    generic.RedirectView,
):
    http_method_names = ["post"]
    model = Lab

    def can_request_lab_membership(self):
        user = self.request.user
        # Also considered requiring lab approval before adding members, but suspect people will want to set up
        # ahead of getting approved to test
        # lab = self.get_object()
        # return user.is_researcher and lab.approved_to_test
        return user.is_researcher

    test_func = can_request_lab_membership

    def get_redirect_url(self, *args, **kwargs):
        return self.request.headers.get("referer", reverse("exp:lab-list"))

    def post(self, request, *args, **kwargs):
        user = self.request.user
        lab = self.get_object()

        # Technically allow re-requesting if already in a lab; won't have any effect
        # but will re-notify lab admins.
        if lab not in user.labs.all():
            # Add the request to the user/lab
            user.requested_labs.add(lab)
            user.save()
            # Notify lab admins so they can go approve the request.
            # TODO: could also handle this via m2m post-add signals on Lab model
            # (see https://docs.djangoproject.com/en/3.0/ref/signals/#m2m-changed)
            researcher_name = user.get_full_name()
            context = {
                "researcher_name": researcher_name,
                "lab_name": lab.name,
                "lab_pk": lab.pk,
            }
            send_mail.delay(
                "notify_lab_admins_of_request_to_join",
                "Researcher {} has requested access to {}".format(
                    researcher_name, lab.name
                ),
                settings.EMAIL_FROM_ADDRESS,
                bcc=list(lab.admin_group.user_set.values_list("username", flat=True)),
                **context,
            )
            messages.success(
                request,
                f"Requested to join {lab.name}. The lab admins have been notified and you will receive an email when your request is approved.",
            )
        else:
            messages.warning(request, f"You are already a member of {lab.name}.")
        return super().post(request, *args, **kwargs)


class LabListView(ResearcherLoginRequiredMixin, UserPassesTestMixin, generic.ListView):
    """
    Shows a list of all labs.
    """

    model = Lab
    raise_exception = True
    template_name = "studies/lab_list.html"
    paginate_by = 10
    ordering = ("name",)

    def user_can_view_labs(self):
        return self.request.user.is_researcher

    test_func = user_can_view_labs

    def get_queryset(self, *args, **kwargs):
        """
        Returns paginated list of items for the LabListView - handles filtering on set, match,
        and sort.
        """
        user = self.request.user
        query_dict = self.request.GET
        lab_set = query_dict.get("set")

        # Originally considered displaying only approved-to-test labs and those you are in.
        # Now simplified to show all labs so people can easily request to join labs
        # ahead of approval.
        if lab_set == "all":
            queryset = Lab.objects.all()
        elif lab_set == "unapproved":
            queryset = Lab.objects.filter(approved_to_test=False)
        else:  # lab_set == "myLabs": (should match default in context["set"] )
            queryset = Lab.objects.filter(
                Q(id__in=user.labs.all()) | Q(id__in=user.requested_labs.all())
            )

        match = query_dict.get("match")
        if match:
            queryset = queryset.filter(
                reduce(
                    operator.and_,
                    (
                        Q(name__icontains=term)
                        | Q(principal_investigator_name__icontains=term)
                        | Q(institution__icontains=term)
                        for term in match.split()
                    ),
                )
            )

        return queryset

    def get_context_data(self, **kwargs):
        """
        Gets the context for the LabListView and supplements with the state, match, and sort query params,
        and some information about which labs the current user is in.
        """
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context["user_labs"] = user.labs.all()
        context["user_requested_labs"] = user.requested_labs.all()
        context["can_approve_labs"] = user.has_perm(
            LabPermission.EDIT_LAB_APPROVAL.prefixed_codename
        )
        context["set"] = self.request.GET.get("set", "myLabs")
        context["match"] = self.request.GET.get("match", "")
        context["page"] = self.request.GET.get("page", "1")
        return context
