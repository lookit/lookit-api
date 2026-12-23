import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum

import boto3
import dateutil
import fleep
from botocore.exceptions import ClientError
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.models import Group, Permission
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.shortcuts import reverse
from django.utils import timezone as dutimezone
from django.utils.html import format_html
from django.utils.translation import gettext as _
from guardian.models import GroupObjectPermissionBase, UserObjectPermissionBase
from guardian.shortcuts import get_users_with_perms
from kombu.utils import cached_property
from model_utils import Choices
from transitions import Event, Machine

from accounts.models import Child, DemographicData, User
from attachment_helpers import get_url
from studies import workflow
from studies.helpers import (
    FrameActionDispatcher,
    ResponseEligibility,
    efp_runner_version_error,
    get_absolute_url,
    get_eligibility_for_response,
    send_mail,
)
from studies.permissions import (
    UMBRELLA_LAB_PERMISSION_MAP,
    LabGroup,
    LabPermission,
    SiteAdminGroup,
    StudyGroup,
    StudyPermission,
    create_groups_for_instance,
)
from studies.tasks import delete_video_from_cloud

logger = logging.getLogger(__name__)
date_parser = dateutil.parser

# Consent ruling stuff
PENDING = "pending"
ACCEPTED = "accepted"
REJECTED = "rejected"
CONSENT_RULINGS = (ACCEPTED, REJECTED, PENDING)

# It would've made more sense to put this in queries.py and import it here, but queries.py imports from this file, so doing it the other way around avoids a circular import.
EFFECTIVELY_TALLIED_Q = models.Q(
    is_tallied_researcher_override__isnull=False,
    is_tallied_researcher_override=True,
) | models.Q(is_tallied_researcher_override__isnull=True, is_tallied=True)

S3_RESOURCE = boto3.resource("s3")
S3_BUCKET = S3_RESOURCE.Bucket(settings.BUCKET_NAME)

dispatch_frame_action = FrameActionDispatcher()


def default_configuration():
    """This function was used in the StudyType model.  The field requiring this has
    been removed.  However, migrations still reference this function
    """
    return {
        # task module should have a build_experiment method decorated as a
        # celery task that takes a study uuid
        "task_module": "studies.tasks",
        "metadata": {
            # defines the default metadata fields for that type of study
            "fields": {
                "player_repo_url": settings.EMBER_EXP_PLAYER_REPO,
                "last_known_player_sha": None,
            }
        },
    }


class Lab(models.Model):
    uuid = models.UUIDField(default=uuid.uuid4, unique=True)
    name = models.CharField(
        max_length=255, unique=True, blank=False, verbose_name="Lab Name"
    )
    slug = models.SlugField(
        max_length=255,
        unique=True,
        null=True,
        default=None,
        verbose_name="Custom URL Slug",
        help_text="A unique URL ending (slug) for the webpage that will show any discoverable, active studies for this lab. "
        'For example, entering "my-lab-name" in this box will produce the custom URL "https://lookit.mit.edu/studies/my-lab-name" '
        "for this lab. Slugs should not contain spaces and can contain letters, numbers, underscores, and/or hyphens.",
    )
    institution = models.CharField(max_length=255, blank=True)
    principal_investigator_name = models.CharField(max_length=255, blank=False)
    contact_email = models.EmailField(
        unique=True,
        verbose_name="Contact Email",
        help_text="This will be the reply-to address when you contact participants, so make sure "
        "it is a monitored address or list that lab members can access.",
    )
    contact_phone = models.CharField(max_length=255, verbose_name="Contact Phone")
    lab_website = models.URLField(
        blank=True,
        verbose_name="Lab Website",
        help_text="A link to an external website, such as your university lab page",
    )
    description = models.TextField(
        blank=False,
        help_text="A short (2-3 sentences), parent-facing description of what "
        "your lab studies or other information of interest to families.",
    )
    irb_contact_info = models.TextField(
        blank=False,
        verbose_name="IRB contact info",
        help_text="A statement about what organization conducts ethical review of your research, "
        "and contact information for that organization. E.g., 'All of our Lookit studies are "
        "approved by MIT's Committee on the Use of Humans as Experimental Subjects (COUHES), "
        "[address], phone: [phone], email: [email].",
    )
    approved_to_test = models.BooleanField(default=False)
    # The related_name convention seems silly, but django complains about reverse
    # accessor clashes if these aren't unique :/ regardless, we won't be using
    # the reverse accessors much so it doesn't really matter.
    guest_group = models.OneToOneField(
        Group, related_name="lab_for_guests", on_delete=models.SET_NULL, null=True
    )
    readonly_group = models.OneToOneField(
        Group, related_name="lab_for_readonly", on_delete=models.SET_NULL, null=True
    )
    member_group = models.OneToOneField(
        Group, related_name="lab_for_members", on_delete=models.SET_NULL, null=True
    )
    admin_group = models.OneToOneField(
        Group, related_name="lab_to_administer", on_delete=models.SET_NULL, null=True
    )
    researchers = models.ManyToManyField(
        "accounts.User",
        blank=True,
        help_text=_(
            "The Users who belong to this Lab. A user in this lab will be able to create "
            "studies associated with this Lab and can be added to this Lab's studies."
        ),
        related_name="labs",
        related_query_name="lab",  # User.objects.filter(lab=...)
    )
    requested_researchers = models.ManyToManyField(
        "accounts.User",
        blank=True,
        help_text=_("The Users who have requested to join this Lab."),
        related_name="requested_labs",
        related_query_name="requested_lab",  # User.objects.filter(requested_lab=...)
    )
    banner = models.ImageField(null=True, blank=True, upload_to="lab_images/")
    badge = models.ImageField(null=True, blank=True, upload_to="lab_images/")
    created_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        permissions = LabPermission
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.principal_investigator_name}, {self.institution})"

    def save(self, *args, **kwargs):
        if self._state.adding and self.created_at is None:
            self.created_at = dutimezone.now()
        super().save(*args, **kwargs)

    def get_response_stats(self) -> dict:
        """Return tallied response counts for this lab, broken down by study type and time range.

        Uses effective_is_tallied logic: researcher override takes precedence over is_tallied.
        """
        one_year_ago = dutimezone.now() - timedelta(days=365)

        base_qs = Response.objects.filter(study__lab=self).filter(EFFECTIVELY_TALLIED_Q)
        internal_qs = base_qs.exclude(study__study_type_id=StudyType.EXTERNAL_ID)
        external_qs = base_qs.filter(study__study_type_id=StudyType.EXTERNAL_ID)

        internal_all = internal_qs.count()
        internal_year = internal_qs.filter(date_created__gte=one_year_ago).count()
        external_all = external_qs.count()
        external_year = external_qs.filter(date_created__gte=one_year_ago).count()

        return {
            "internal_all_time": internal_all,
            "internal_last_year": internal_year,
            "external_all_time": external_all,
            "external_last_year": external_year,
            "total_all_time": internal_all + external_all,
            "total_last_year": internal_year + external_year,
        }


# Using Direct foreign keys for guardian, see:
# https://django-guardian.readthedocs.io/en/stable/userguide/performance.html
class LabUserObjectPermission(UserObjectPermissionBase):
    content_object = models.ForeignKey(Lab, on_delete=models.CASCADE)


class LabGroupObjectPermission(GroupObjectPermissionBase):
    content_object = models.ForeignKey(Lab, on_delete=models.CASCADE)


@receiver(post_save, sender=User)
def add_researcher_to_labs(sender, **kwargs):
    """
    Add researchers to default labs upon initial creation. Note will need to add researchers
    to labs if turning a participant account into a researcher account.
    """
    user, created = (kwargs["instance"], kwargs["created"])
    # Note: if new researcher creation will involve setting saving first,
    # # then editing, will need to add groups at that point too.
    if user.is_researcher and created:
        if Lab.objects.filter(name="Demo lab").exists():
            demo_lab = Lab.objects.get(name="Demo lab")
            demo_lab.researchers.add(user)
            demo_lab.readonly_group.user_set.add(user)
            demo_lab.save()
        if Lab.objects.filter(name="Sandbox lab").exists():
            sandbox_lab = Lab.objects.get(name="Sandbox lab")
            sandbox_lab.researchers.add(user)
            sandbox_lab.guest_group.user_set.add(user)
            sandbox_lab.save()


@receiver(post_save, sender=Lab)
def lab_post_save(sender, **kwargs):
    """
    Create groups for all newly created Lab instances.
    We only run on Lab creation to avoid having to check
    existence on each call to Lab.save.
    """
    lab, created = kwargs["instance"], kwargs["created"]

    if created:
        create_groups_for_instance(
            lab, LabGroup, Group, Permission, LabGroupObjectPermission
        )


@receiver(pre_save, sender=Lab)
def notify_lab_of_approval(sender, instance, **kwargs):
    """
    If lab is approved, email the lab admins to let them know.
    """
    lab_in_db = Lab.objects.filter(pk=instance.id).first()
    if not lab_in_db:
        return
    if (not lab_in_db.approved_to_test) and instance.approved_to_test:
        context = {"lab_name": instance.name, "lab_id": instance.pk}
        send_mail.delay(
            "notify_lab_admins_of_approval",
            "Lab Approval Notification",
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(instance.admin_group.user_set.values_list("username", flat=True)),
            **context,
        )


class StudyTypeEnum(Enum):
    external = "External Study (Choose this if you are posting a study link rather using an experiment builder)"
    ember_frame_player = "Lookit/Ember Frame Player (Default experiment builder)"
    jspsych = "jsPsych"


class StudyType(models.Model):
    # Primary key of the external study type row. Use this in queries, where the
    # is_external property cannot be used.
    EXTERNAL_ID = 2

    name = models.CharField(max_length=255, blank=False, null=False)

    def __str__(self):
        return self.name

    @classmethod
    def default_pk(cls):
        return 1

    @property
    def is_ember_frame_player(self):
        return self.id == 1

    @property
    def is_external(self):
        return self.id == self.EXTERNAL_ID

    @property
    def is_jspsych(self):
        return self.id == 3

    @property
    def display_name(self):
        if self.is_external:
            return "External"
        else:
            return "Internal"

    @classmethod
    def get_ember_frame_player(cls):
        return cls.objects.get(id=1)

    @classmethod
    def get_external(cls):
        return cls.objects.get(id=cls.EXTERNAL_ID)

    @classmethod
    def get_jspsych(cls):
        return cls.objects.get(id=3)


class JSPsychPlugin(models.Model):
    class Category(models.TextChoices):
        JSPSYCH_LIBRARY = "jspsych-library", "jsPsych Library"
        JSPSYCH = "jspsych", "Core jsPsych"
        JSPSYCH_CONTRIB = "jspsych-contrib", "jsPsych-contrib"
        CHS_JSPSYCH = "chs-jspsych", "CHS jsPsych"

    class FileType(models.TextChoices):
        JS = "js", "JavaScript"
        CSS = "css", "CSS"

    name = models.CharField(max_length=255)
    url = models.URLField(max_length=500)
    integrity = models.CharField(max_length=255)
    category = models.CharField(max_length=20, choices=Category.choices)
    file_type = models.CharField(
        max_length=3, choices=FileType.choices, default=FileType.JS
    )
    order = models.PositiveSmallIntegerField(default=0)
    docs_url = models.URLField(blank=True)
    autoload = models.BooleanField(default=False)
    show_in_ui = models.BooleanField(default=True)
    provides = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "jsPsych plugin"
        verbose_name_plural = "jsPsych plugins"

    def __str__(self):
        return self.name

    @property
    def label_html(self):
        """Custom label for plugin that appends version and/or docs link in parentheses, if they exist."""
        version_html = format_html("v{}", self.version) if self.version else ""
        docs_html = (
            format_html(
                '<a href="{}" target="_blank" rel="noopener noreferrer">docs</a>',
                self.docs_url,
            )
            if self.docs_url
            else ""
        )
        if version_html and docs_html:
            suffix = format_html(
                ' <span class="text-muted">({}, {})</span>', version_html, docs_html
            )
        elif version_html or docs_html:
            suffix = format_html(
                ' <span class="text-muted">({})</span>', version_html or docs_html
            )
        else:
            suffix = ""
        return format_html("{}{}", self.name, suffix)

    @property
    def version(self):
        """
        Gets the current package version, based on the package URL. Returns an empty string if no match is found.
        """
        match = re.search(r"@([\d.]+(?:-[\w.]+)?)", self.url)
        return match.group(1) if match else ""

    def _get_default_docs_url(self):
        if self.category == self.Category.JSPSYCH:
            match = re.search(r"@jspsych/(plugin|extension)-([^@/]+)", self.url)
            if match:
                kind, name = match.group(1), match.group(2)
                return f"https://www.jspsych.org/latest/{kind}s/{name}/"
        elif self.category == self.Category.JSPSYCH_CONTRIB:
            match = re.search(
                r"@jspsych-contrib/((?:plugin|extension)-[^@/]+)", self.url
            )
            if match:
                return f"https://github.com/jspsych/jspsych-contrib/tree/main/packages/{match.group(1)}/"
        elif self.category == self.Category.CHS_JSPSYCH:
            match = re.search(r"@lookit/([^@/]+)", self.url)
            if match:
                return f"https://lookit.readthedocs.io/projects/chs-jspsych/en/latest/{match.group(1)}/"
        return ""

    def save(self, *args, **kwargs):
        """
        Sets a default documentation URL when the package is first created/saved, based on the package name and category.
        This does not run again after the docs_url has available so that it can be manually modified without being overwritten.
        """
        if not self.docs_url:
            self.docs_url = self._get_default_docs_url()
        super().save(*args, **kwargs)


def default_study_structure():
    return {"frames": {}, "sequence": []}


def default_exit_url():
    return get_absolute_url(reverse("web:studies-history"))


class AtomicEvent(Event):
    """A study transition that is written whole or not at all.

    transitions runs an event's ``before`` hooks, the state change, the ``after`` hooks and
    Study._finalize_state_change one after another, with nothing to undo the earlier ones
    when a later one raises. Running them all in one savepoint means a failure anywhere
    rolls back everything the transition wrote, including the study credit that a
    ``before`` hook reserved for a submission or spent for an approval. That holds even
    though ChangeStudyStatusView catches the error and the request still commits
    (ATOMIC_REQUESTS). Callbacks registered with transaction.on_commit inside the savepoint
    are discarded with it, so a failed retraction releases no credit.

    Every event the machine creates uses this class, the automatic ``to_<state>`` ones
    included.
    """

    def trigger(self, model, *args, **kwargs):
        state_before = getattr(model, self.machine.model_attribute)
        try:
            with transaction.atomic():
                return super().trigger(model, *args, **kwargs)
        except BaseException:
            # Put the in-memory state back too, so a caller that catches the error and then
            # saves the study does not write a state the transition never reached.
            setattr(model, self.machine.model_attribute, state_before)
            raise


class StudyMachine(Machine):
    event_cls = AtomicEvent


class Study(models.Model):
    MONITORING_FIELDS = [
        "structure",
        "generator",
        "use_generator",
        "name",
        "short_description",
        "purpose",
        "duration",
        "contact_info",
        "image",
        "exit_url",
        "metadata",
        "study_type",
        "compensation_description",
        "lab",
    ]

    DAY_CHOICES = [(i, i) for i in range(0, 32)]
    MONTH_CHOICES = [(i, i) for i in range(0, 12)]
    YEAR_CHOICES = [(i, i) for i in range(0, 19)]
    salt = models.UUIDField(default=uuid.uuid4, unique=True)
    hash_digits = models.IntegerField(default=6)
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    name = models.CharField(max_length=255, blank=False, null=False, db_index=True)
    date_modified = models.DateTimeField(auto_now=True)
    status_change_date = models.DateTimeField(null=True)
    priority = models.IntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(99)], default=99
    )
    preview_summary = models.CharField(max_length=300, default="")
    short_description = models.TextField()
    purpose = models.TextField()
    criteria = models.TextField()
    duration = models.TextField()
    contact_info = models.TextField()
    min_age_days = models.IntegerField(default=0, choices=DAY_CHOICES)
    min_age_months = models.IntegerField(default=0, choices=MONTH_CHOICES)
    min_age_years = models.IntegerField(default=0, choices=YEAR_CHOICES)
    max_age_days = models.IntegerField(default=0, choices=DAY_CHOICES)
    max_age_months = models.IntegerField(default=0, choices=MONTH_CHOICES)
    max_age_years = models.IntegerField(default=0, choices=YEAR_CHOICES)
    image = models.ImageField(null=True, upload_to="study_images/")
    exit_url = models.URLField(default=default_exit_url)
    comments = models.TextField(blank=True, null=True)
    comments_extra = models.JSONField(blank=True, null=True, default=dict)
    study_type = models.ForeignKey(
        "StudyType",
        on_delete=models.PROTECT,
        null=False,
        blank=False,
        verbose_name="type",
    )
    lab = models.ForeignKey(
        Lab,
        on_delete=models.PROTECT,  # don't allow deleting lab without moving out studies. Could also switch to a default lab.
        related_name="studies",
        related_query_name="study",
        null=True,
    )
    structure = models.JSONField(default=default_study_structure)
    use_generator = models.BooleanField(default=False)
    generator = models.TextField(default="")
    display_full_screen = models.BooleanField(default=True)
    state = models.CharField(
        choices=workflow.STATE_CHOICES,
        max_length=25,
        default=workflow.STATE_CHOICES.created,
        db_index=True,
    )
    public = models.BooleanField(default=False)
    shared_preview = models.BooleanField(default=False)
    creator = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)

    metadata = models.JSONField(default=dict)
    built = models.BooleanField(default=False)
    is_building = models.BooleanField(default=False)
    compensation_description = models.TextField(blank=True)
    criteria_expression = models.TextField(blank=True, default="")
    max_responses = models.IntegerField(
        null=True,
        blank=True,
        default=None,
        validators=[MinValueValidator(1)],
    )
    must_have_participated = models.ManyToManyField(
        "self", blank=True, symmetrical=False, related_name="expected_participation"
    )
    must_not_have_participated = models.ManyToManyField(
        "self", blank=True, symmetrical=False, related_name="expected_nonparticipation"
    )
    jspsych_plugins = models.ManyToManyField(
        JSPsychPlugin,
        blank=True,
        related_name="studies",
    )

    # Groups
    # The related_name convention seems silly, but django complains about reverse
    # accessor clashes if these aren't unique :/ regardless, we won't be using
    # the reverse accessors much so it doesn't really matter.
    preview_group = models.OneToOneField(
        Group, related_name="study_to_preview", on_delete=models.SET_NULL, null=True
    )
    design_group = models.OneToOneField(
        Group, related_name="study_to_design", on_delete=models.SET_NULL, null=True
    )
    analysis_group = models.OneToOneField(
        Group, related_name="study_for_analysis", on_delete=models.SET_NULL, null=True
    )
    submission_processor_group = models.OneToOneField(
        Group,
        related_name="study_for_submission_processing",
        on_delete=models.SET_NULL,
        null=True,
    )
    researcher_group = models.OneToOneField(
        Group, related_name="study_for_research", on_delete=models.SET_NULL, null=True
    )
    manager_group = models.OneToOneField(
        Group, related_name="study_to_manage", on_delete=models.SET_NULL, null=True
    )
    admin_group = models.OneToOneField(
        Group, related_name="study_to_administer", on_delete=models.SET_NULL, null=True
    )

    def all_study_groups(self):
        """Returns a list of all the groups that grant permissions on this study"""
        return [
            self.preview_group,
            self.design_group,
            self.analysis_group,
            self.submission_processor_group,
            self.researcher_group,
            self.manager_group,
            self.admin_group,
        ]

    def get_group_of_researcher(self, user):
        """Returns label for the highest-level group the researcher is in for this study, or None if not in any study groups"""
        user_groups = user.groups.all()
        if self.admin_group in user_groups:
            return "Admin"
        if self.manager_group in user_groups:
            return "Manager"
        if self.researcher_group in user_groups:
            return "Researcher"
        if self.submission_processor_group in user_groups:
            return "Submission Processor"
        if self.analysis_group in user_groups:
            return "Analysis"
        if self.design_group in user_groups:
            return "Design"
        if self.preview_group in user_groups:
            return "Preview"
        return None

    def __init__(self, *args, **kwargs):
        super(Study, self).__init__(*args, **kwargs)
        self.machine = StudyMachine(
            self,
            states=workflow.states,
            transitions=workflow.transitions,
            initial=self.state,
            send_event=True,
            after_state_change="_finalize_state_change",
        )

    def __str__(self):
        return f"<Study: {self.name} ({self.uuid})>"

    class Meta:
        permissions = StudyPermission
        ordering = ["name"]

    class JSONAPIMeta:
        resource_name = "studies"
        lookup_field = "uuid"

    def users_with_study_perms(self, study_perm: StudyPermission):
        users_with_perms = get_users_with_perms(
            self, only_with_perms_in=[study_perm.codename]
        )
        if self.lab and study_perm in UMBRELLA_LAB_PERMISSION_MAP:
            umbrella_lab_perm = UMBRELLA_LAB_PERMISSION_MAP.get(study_perm)
            users_with_perms = users_with_perms.union(
                get_users_with_perms(
                    self.lab, only_with_perms_in=[umbrella_lab_perm.codename]
                )
            )
        return users_with_perms

    @cached_property
    def begin_date(self):
        try:
            return self.logs.filter(action="active").first().created_at
        except AttributeError:
            return None

    @property
    def participants(self):
        """Get all participants for the given study."""
        participants = self.responses.values_list("child__user", flat=True)
        return User.objects.filter(pk__in=participants)

    @property
    def judgeable_responses(self):
        return self.responses.filter(completed_consent_frame=True)

    @property
    def responses_with_consent_videos(self):
        """Custom Queryset for the Consent Manager view."""
        return (
            self.judgeable_responses.prefetch_related(
                models.Prefetch(
                    "videos", queryset=Video.objects.filter(is_consent_footage=True)
                ),
                "consent_rulings",
            )
            .select_related("child", "child__user")
            .order_by("-date_created")
            .all()
        )

    @property
    def responses_with_all_videos(self):
        """Custom Queryset for the Consent Manager view."""
        return (
            self.judgeable_responses.prefetch_related("videos", "consent_rulings")
            .select_related("child", "child__user")
            .order_by("-date_created")
            .all()
        )

    @property
    def consented_responses(self):
        """Get responses for which we have a valid "accepted" consent ruling."""
        # Create the subquery where we get the action from the most recent ruling.
        newest_ruling_subquery = models.Subquery(
            ConsentRuling.objects.filter(response=models.OuterRef("pk"))
            .order_by("-created_at")
            .values("action")[:1]
        )

        # Annotate that value as "current ruling" on our response queryset.
        annotated = self.responses_with_all_videos.annotate(
            current_ruling=newest_ruling_subquery
        )

        # Only return the things for which our annotated property == accepted.
        return annotated.filter(current_ruling="accepted")

    def responses_for_researcher(self, user):
        """Return all responses to this study that the researcher has access to read"""

        if self.study_type.is_external:
            responses = self.responses
        else:
            responses = self.consented_responses

        responses = responses.filter(study_type=self.study_type)

        if not user.has_study_perms(StudyPermission.READ_STUDY_RESPONSE_DATA, self):
            responses = responses.filter(is_preview=True)
        if not user.has_study_perms(StudyPermission.READ_STUDY_PREVIEW_DATA, self):
            responses = responses.filter(is_preview=False)

        return responses

    @property
    def videos_for_consented_responses(self):
        """Gets videos but only for consented responses."""
        return Video.objects.filter(response_id__in=self.consented_responses)

    @property
    def tallied_response_count(self) -> int:
        """Return the count of effectively tallied responses for the max_responses limit.

        Uses the stored is_tallied field (set and kept in sync by the update_is_tallied_on_response_save
        and update_is_tallied_on_consent_ruling_save signals), with is_tallied_researcher_override
        taking precedence when set.

        Returns:
            int: Count of tallied responses
        """
        return self.responses.filter(EFFECTIVELY_TALLIED_Q).count()

    @property
    def has_reached_max_responses(self) -> bool:
        """Check if the study has reached its maximum number of tallied responses.

        Returns:
            bool: True if max_responses is set and the limit has been reached
        """
        if self.max_responses is None:
            return False
        return self.tallied_response_count >= self.max_responses

    def check_and_pause_if_at_max_responses(
        self, send_researcher_email=False, request=None
    ):
        """Check if max responses reached and pause the study if so.

        Only pauses if the study is currently active. Uses the state machine's
        pause trigger to properly transition and run callbacks.
        If the study is not active, this method is used to optionally display a banner message, with no state transition.

        Args:
            send_researcher_email: If True, send notification email to researchers
                with CHANGE_STUDY_STATUS permission.
            request: If provided, display a Django messages banner to the user.
        """
        if self.max_responses is None:
            return

        if not self.has_reached_max_responses:
            return

        # Refresh from DB to ensure the in-memory study is current before
        # the pause transition triggers a save (via _finalize_state_change).
        self.refresh_from_db()

        # Use the state machine's pause trigger to properly transition
        # and run callbacks (like notify_administrators_of_pause).
        # Note: no explicit save() needed here because the state machine's
        # _finalize_state_change callback already saves the model.
        if self.state == "active":
            self.pause()  # No user since this is system-triggered

            if send_researcher_email:
                self._notify_researchers_of_max_responses_pause()

            if request:
                messages.warning(
                    request,
                    f'Study "{self.name}" has been automatically paused because it '
                    f"reached the response limit ({self.tallied_response_count}/{self.max_responses}).",
                )
        else:
            # Study is not active, so not state transition is needed. Just notify the researcher that they cannot start the study.
            if request:
                messages.warning(
                    request,
                    f'Study "{self.name}" has reached the response limit ({self.tallied_response_count}/{self.max_responses}).',
                )

    def check_and_pause_if_out_of_points(self) -> bool:
        """After one of this study's responses becomes tallied: if the lab has run out of
        points, pause the lab's active studies, as the cutover sweep does, and email their
        researchers. Does nothing before the accounting cutover. Never raises.

        Returns whether this study was paused.
        """
        from accounting import points_gate

        result = points_gate.pause_lab_if_out_of_points(self)
        return bool(result) and self.id in result["study_ids"]

    @property
    def consent_videos(self):
        return self.videos.filter(is_consent_footage=True)

    @property
    def end_date(self):
        try:
            return self.logs.filter(action="deactivated").first().created_at
        except AttributeError:
            return None

    @property
    def needs_to_be_built(self):
        return self.study_type.is_ember_frame_player and not self.built

    @property
    def expressed_interest_count(self) -> int:
        """Return the number of responses that aren't previews.  This is interpreted as "expressed
        interest".

        Returns:
            int: Count of responses
        """
        return self.responses.filter(is_preview=False).count()

    @property
    def show_videos(self):
        return self.study_type.is_ember_frame_player or self.study_type.is_jspsych

    @property
    def show_frame_data(self):
        return self.study_type.is_ember_frame_player or self.study_type.is_jspsych

    @property
    def show_consent(self):
        return self.study_type.is_ember_frame_player or self.study_type.is_jspsych

    @property
    def show_responses(self):
        return self.study_type.is_ember_frame_player

    @property
    def show_build_experiment_runner(self):
        return self.study_type.is_ember_frame_player

    @property
    def show_expressed_interest(self):
        return self.study_type.is_external

    @property
    def show_scheduled(self):
        return self.study_type.is_external and self.metadata["scheduled"]

    @property
    def show_study_link(self):
        return not self.study_type.is_ember_frame_player or self.built

    @property
    def days_submitted(self):
        if self.state != "submitted":
            return None
        # status_change_date is set on every workflow state transition, so for a submitted study it is the submission date.
        # It was added in a migration without a backfill, so it may be null for older studies.
        date = self.status_change_date
        if not date:
            log = (
                StudyLog.objects.filter(study=self, action="submitted")
                .order_by("-created_at")
                .first()
            )
            if log:
                date = log.created_at
        if date:
            return (dutimezone.now() - date).days
        else:
            return None

    @property
    def approved_by(self):
        user = (
            StudyLog.objects.filter(study=self, action="submitted")
            .order_by("-created_at")
            .first()
            .user
        )
        return f"{user.given_name} {user.family_name}"

    # WORKFLOW CALLBACKS

    def clone(self):
        """Create a new, unsaved copy of the study."""
        copy = self.__class__.objects.get(pk=self.pk)
        copy.id = None
        copy.salt = uuid.uuid4()
        copy.public = False
        copy.state = "created"
        copy.name = "Copy of " + copy.name

        # empty the fks
        fk_field_names = [
            f.name
            for f in self._meta.model._meta.get_fields()
            if isinstance(f, (models.ForeignKey))
        ]
        for field_name in fk_field_names:
            setattr(copy, field_name, None)
        try:
            copy.uuid = uuid.uuid4()
        except AttributeError:
            pass
        return copy

    def notify_administrators_of_submission(self, ev):
        context = {
            "lab_name": self.lab.name,
            "study_name": self.name,
            "study_id": self.pk,
            "study_uuid": str(self.uuid),
            "researcher_name": ev.kwargs.get("user").get_short_name(),
            "action": ev.transition.dest,
            "comments": self.comments,
        }
        send_mail.delay(
            "notify_admins_of_study_action",
            "Study Submission Notification",
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                Group.objects.get(
                    name=SiteAdminGroup.LOOKIT_ADMIN.name
                ).user_set.values_list("username", flat=True)
            ),
            reply_to=[ev.kwargs.get("user").username],
            **context,
        )

    def notify_submitter_of_approval(self, ev):
        context = {
            "study_name": self.name,
            "study_id": self.pk,
            "approved": True,
            "comments": self.comments,
        }
        send_mail.delay(
            "notify_researchers_of_approval_decision",
            "{} Approval Notification".format(self.name),
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                self.users_with_study_perms(
                    StudyPermission.CHANGE_STUDY_STATUS
                ).values_list("username", flat=True)
            ),
            **context,
        )

    def notify_submitter_of_rejection(self, ev):
        context = {
            "study_name": self.name,
            "study_id": self.pk,
            "approved": False,
            "comments": self.comments,
        }
        send_mail.delay(
            "notify_researchers_of_approval_decision",
            "{}: Changes requested notification".format(self.name),
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                self.users_with_study_perms(
                    StudyPermission.CHANGE_STUDY_STATUS
                ).values_list("username", flat=True)
            ),
            **context,
        )

    def notify_submitter_of_recission(self, ev):
        context = {"study_name": self.name}
        send_mail.delay(
            "notify_researchers_of_approval_rescission",
            "{} Rescinded Notification".format(self.name),
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                self.users_with_study_perms(
                    StudyPermission.CHANGE_STUDY_STATUS
                ).values_list("username", flat=True)
            ),
            **context,
        )

    def notify_administrators_of_retraction(self, ev):
        context = {
            "lab_name": self.lab.name,
            "study_name": self.name,
            "study_id": self.pk,
            "study_uuid": str(self.uuid),
            "researcher_name": ev.kwargs.get("user").get_short_name(),
            "action": ev.transition.dest,
        }
        send_mail.delay(
            "notify_admins_of_study_action",
            "Study Retraction Notification",
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                Group.objects.get(
                    name=SiteAdminGroup.LOOKIT_ADMIN.name
                ).user_set.values_list("username", flat=True)
            ),
            **context,
        )

    def check_if_built(self, ev):
        """Check if study is built.

        :param ev: The event object
        :type ev: transitions.core.EventData
        :raise: RuntimeError
        """
        if self.needs_to_be_built:
            raise RuntimeError(
                f'Cannot activate the study "{self.name}" ({self.id}) because the experiment runner has not been built!'
            )

    def check_if_at_max_responses(self, ev):
        """Check if study has reached its max responses value before activating/starting.

        :param ev: The event object
        :type ev: transitions.core.EventData
        :raise: RuntimeError
        """
        if self.has_reached_max_responses:
            raise RuntimeError(
                f'Cannot activate the study "{self.name}" ({self.id}) because it has reached its maximum number of responses. Be sure to handle all pending consents and review existing responses, as this may open up slots. Then increase the response limit in the Study Ad if necessary, and try starting the study again.'
            )

    def check_if_allowance_exhausted(self, ev):
        """From the accounting cutover, refuse to activate a study with no points to spend.

        A thin wrapper: accounting.points_gate decides. This is the interim check, on the
        points spendable now; Stage 8's quota replaces it (P18).

        :param ev: The event object
        :type ev: transitions.core.EventData
        :raise: RuntimeError
        """
        from accounting import points_gate

        refusal = points_gate.activation_refusal(self)
        if refusal:
            raise RuntimeError(refusal)

    def get_efp_runner_version_error(self):
        """Check whether this study's pinned experiment runner version is still usable.

        Returns the researcher-facing EFP version message if it's a old Pipe version,
        or None if the version is recent enough (newer than the cutoff date).
        This only applies to Ember Frame Player studies using the default runner
        repo; everything else is exempt and always returns None.

        Callers decide how to surface the message (a RuntimeError that aborts a state
        transition, a messages.error that blocks a build), which is why this returns a
        string rather than raising.
        """
        if not self.study_type.is_ember_frame_player:
            return None

        metadata = self.metadata or {}

        # URL falls back to the default repo when player_repo_url is missing, which is probably only
        # the case for a study that has never been saved through the EFP design form.
        # Use "or" rather than metadata.get() with a default, since the default only applies
        # when the key is absent. We want the default when the URL key is present but has a value of None.
        # (Otherwise the value would stay None, and is_default_player_repo(None) is False, and the study gets
        # silently exempted from the check as if it were on a custom fork.)
        player_repo_url = (
            metadata.get("player_repo_url") or settings.EMBER_EXP_PLAYER_REPO
        )

        return efp_runner_version_error(
            player_repo_url, metadata.get("last_known_player_sha")
        )

    def check_and_reserve_study_credit(self, ev):
        """Reserve the study credit that admits this study for review (P13, P14).

        Runs inline in the ``before`` phase of submit and resubmit, so a lab without a
        usable credit gets InsufficientStudyCredits, a RuntimeError like the other check_*
        hooks raise: the transition stops and the researcher sees the message. Reserving is
        idempotent, so a resubmission reuses the study's credit. Does nothing before the
        gate turns on at ACCOUNTING_CHARGING_STARTS_AT.
        """
        from accounting import services

        services.check_and_reserve_study_credit(self, actor=ev.kwargs.get("user"))

    def check_and_take_study_credit(self, ev):
        """Make sure the study holds a spent credit as it starts (decisions 2026-12-21).

        Approval spends a study's credit, so this is for the studies approved before the
        cutover, which need one to run from then on: the first start after it takes a credit
        and spends it at once. Any other study takes nothing here. A lab without a usable
        credit gets InsufficientStudyCredits, a RuntimeError, so the study stays where it
        is and the researcher sees the message. Runs inside the transition's savepoint, so
        a later refusal undoes the credit. Does nothing before the gate turns on.
        """
        from accounting import services

        services.check_and_take_study_credit(self, actor=ev.kwargs.get("user"))

    def spend_study_credit(self, ev):
        """Spend the study's credit as part of its approval (P14, P15).

        Runs inline in the ``before`` phase of approve, inside the transition's savepoint,
        so a study is never approved without spending a credit. A study submitted before
        the cutover holds none yet, and takes one now. If the lab has no usable credit,
        this raises InsufficientStudyCredits, a RuntimeError: the study stays submitted and
        the admin sees the message. Does nothing before the gate turns on.
        """
        from accounting import services

        services.spend_study_credit(self, actor=ev.kwargs.get("user"))

    def release_study_credit_if_unapproved(self, ev):
        """Give back the study's credit once its retraction or deletion commits (P14).

        Releases only a credit that is still reserved: one spent by an approval stays
        spent, which is why deleting an approved study gives nothing back.
        """
        from accounting import services

        actor = ev.kwargs.get("user")
        transaction.on_commit(
            lambda: services.release_study_credit_if_unapproved(self, actor=actor),
            robust=True,
        )

    def require_study_credit(self, ev):
        """Refuse to save a study as submitted without a study credit, or as approved or
        active without a spent one (P13, P14).

        The submit, resubmit, approve and activate hooks reserve and spend the credit; this
        catches any other way into those states, such as the machine's automatic
        to_submitted() or to_active(), or a transition added later without the hook. It
        runs inside the
        transition's savepoint, so raising undoes the transition.
        """
        from accounting import services

        spent = ev.transition.dest != "submitted"
        if services.credit_gate_is_on() and not services.holds_study_credit(
            self, spent=spent
        ):
            raise RuntimeError(
                f'Cannot {ev.event.name} the study "{self.name}" ({self.id}): it holds no '
                f"{'spent ' if spent else ''}study credit. Please contact "
                f"{services.SUPPORT_CONTACT}."
            )

    def check_efp_runner_version(self, ev):
        """Refuse to change state if the experiment runner version is deprecated.

        This is a wrapper for get_efp_runner_version_error. It is only called by
        state transitions in workflow.py, so it takes an event object, which is
        the triggering event (state change). If the version is too old, it raises
        an error, which stops the state change, and provides the user-facing message.

        :param ev: The event object
        :type ev: transitions.core.EventData
        :raise: RuntimeError
        """
        error = self.get_efp_runner_version_error()
        if error:
            raise RuntimeError(
                f'Cannot {ev.event.name} the study "{self.name}" ({self.id}): {error}'
            )

    def notify_administrators_of_activation(self, ev):
        context = {
            "lab_name": self.lab.name,
            "study_name": self.name,
            "study_id": self.pk,
            "study_uuid": str(self.uuid),
            "researcher_name": ev.kwargs.get("user").get_short_name(),
            "action": ev.transition.dest,
        }
        send_mail.delay(
            "notify_admins_of_study_action",
            "Study Activation Notification",
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                Group.objects.get(
                    name=SiteAdminGroup.LOOKIT_ADMIN.name
                ).user_set.values_list("username", flat=True)
            ),
            **context,
        )

    def notify_administrators_of_pause(self, ev):
        user = ev.kwargs.get("user")
        system_reason = ev.kwargs.get("system_reason", "max responses reached")
        caller_name = user.get_short_name() if user else f"System ({system_reason})"
        context = {
            "lab_name": self.lab.name,
            "study_name": self.name,
            "study_id": self.pk,
            "study_uuid": str(self.uuid),
            "researcher_name": caller_name,
            "action": ev.transition.dest,
        }
        send_mail.delay(
            "notify_admins_of_study_action",
            "Study Pause Notification",
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                Group.objects.get(
                    name=SiteAdminGroup.LOOKIT_ADMIN.name
                ).user_set.values_list("username", flat=True)
            ),
            **context,
        )

    def _notify_researchers_of_max_responses_pause(self):
        """Send email to researchers notifying them the study was auto-paused
        because it reached the maximum number of responses."""
        context = {
            "study_name": self.name,
            "study_id": self.pk,
            "study_uuid": str(self.uuid),
            "max_responses": self.max_responses,
            "tallied_response_count": self.tallied_response_count,
        }
        send_mail.delay(
            "notify_researchers_of_max_responses_pause",
            f"{self.name}: Study paused - response limit reached",
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                self.users_with_study_perms(
                    StudyPermission.CHANGE_STUDY_STATUS
                ).values_list("username", flat=True)
            ),
            **context,
        )

    def _notify_researchers_of_accounting_pause(self, template, subject):
        from accounting.services import SUPPORT_CONTACT

        context = {
            "study_name": self.name,
            "study_id": self.pk,
            "study_uuid": str(self.uuid),
            "lab_name": self.lab.name,
            "support_contact": SUPPORT_CONTACT,
        }
        send_mail.delay(
            template,
            f"{self.name}: {subject}",
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                self.users_with_study_perms(
                    StudyPermission.CHANGE_STUDY_STATUS
                ).values_list("username", flat=True)
            ),
            **context,
        )

    def notify_researchers_of_points_pause(self):
        """Tell researchers the study was paused because the lab has no points."""
        self._notify_researchers_of_accounting_pause(
            "notify_researchers_of_points_pause",
            "Study paused - your lab has no points",
        )

    def notify_researchers_of_credit_pause(self):
        """Tell researchers the accounting cutover paused the study because the lab's study
        credits cannot cover all its active studies."""
        self._notify_researchers_of_accounting_pause(
            "notify_researchers_of_credit_pause",
            "Study paused - your lab needs study credits",
        )

    def notify_administrators_of_deactivation(self, ev):
        context = {
            "lab_name": self.lab.name,
            "study_name": self.name,
            "study_id": self.pk,
            "study_uuid": str(self.uuid),
            "researcher_name": ev.kwargs.get("user").get_short_name(),
            "action": ev.transition.dest,
        }
        send_mail.delay(
            "notify_admins_of_study_action",
            "Study Deactivation Notification",
            settings.EMAIL_FROM_ADDRESS,
            bcc=list(
                Group.objects.get(
                    name=SiteAdminGroup.LOOKIT_ADMIN.name
                ).user_set.values_list("username", flat=True)
            ),
            **context,
        )

    # Runs for every transition to log action
    def _log_action(self, ev):
        extra = {"comments": ev.model.comments}
        extra.update(ev.model.comments_extra)

        StudyLog.objects.create(
            action=ev.state.name,
            study=ev.model,
            user=ev.kwargs.get("user"),
            extra=extra,
        )

    # Runs for every transition to save state and log action
    def _finalize_state_change(self, ev):
        if ev.transition.dest in ("submitted", "approved", "active"):
            ev.model.require_study_credit(ev)
        ev.model.status_change_date = dutimezone.now()
        ev.model.save()
        self._log_action(ev)

    def columns_included_in_summary(self):
        """Here are a list of columns used in the researchers experiment data
        view.  There is an assumption that summary columns for jspsych and EFP
        experiments will be the same.

        Returns:
            List[Str]: columns for data summary
        """
        if self.study_type.is_external:
            return [
                "response__id",
                "response__uuid",
                "response__date_created",
                "response__eligibility",
                "response__parent_feedback",
                "response__birthdate_difference",
                "response__databrary",
                "response__is_preview",
                "participant__global_id",
                "participant__hashed_id",
                "participant__nickname",
                "child__global_id",
                "child__hashed_id",
                "child__name",
                "child__age_rounded",
                "child__gender",
                "child__age_at_birth",
                "child__language_list",
                "child__condition_list",
                "child__additional_information",
            ]
        else:
            return [
                "response__id",
                "response__uuid",
                "response__date_created",
                "response__completed",
                "response__withdrawn",
                "response__eligibility",
                "response__parent_feedback",
                "response__birthdate_difference",
                "response__video_privacy",
                "response__databrary",
                "response__is_preview",
                "response__sequence",
                "participant__global_id",
                "participant__hashed_id",
                "participant__nickname",
                "child__global_id",
                "child__hashed_id",
                "child__name",
                "child__age_rounded",
                "child__gender",
                "child__age_at_birth",
                "child__language_list",
                "child__condition_list",
                "child__additional_information",
            ]

    def columns_included_in_status(self):
        """A list of columns used in the researchers experiment data
        view that relate to the response tallied/untallied status. There is an assumption that summary columns for jspsych and EFP
        experiments will be the same.

        Returns:
            List[Str]: columns for response status summary
        """
        response_status_columns = [
            "response__eligibility",
            "response__is_preview",
            "response__is_tallied_researcher_override",
        ]
        if not self.study_type.is_external:
            response_status_columns.extend(
                [
                    "response__completed",
                    "response__withdrawn",
                    "response__eligibility",
                    "response__is_preview",
                ]
            )

        return response_status_columns


# Using Direct foreign keys for guardian, see:
# https://django-guardian.readthedocs.io/en/stable/userguide/performance.html
# Opting not to use "enabled" feature and just to load custom perms directly.
class StudyUserObjectPermission(UserObjectPermissionBase):
    content_object = models.ForeignKey(Study, on_delete=models.CASCADE)


class StudyGroupObjectPermission(GroupObjectPermissionBase):
    content_object = models.ForeignKey(Study, on_delete=models.CASCADE)


@receiver(post_save, sender=Study)
def add_study_created_log(sender, instance, created, **kwargs):
    if created:
        StudyLog.objects.create(action="created", study=instance, user=instance.creator)


def _field_is_changed(field, current, new, build_changed_metadata):
    """Return True if the field value has meaningfully changed."""
    if (
        field == "metadata"
        and build_changed_metadata
        and not current.get("last_known_player_sha", None)
    ):
        return False  # Skip, since we're technically just encoding the most recent SHA.
    if (
        field == "structure"
        and current.get("frames") == new.get("frames")
        and current.get("sequence") == new.get("sequence")
    ):
        return False  # Skip, since the actual JSON content is the same - only exact_text changing
    if new != current:
        # For file fields (e.g. image), None and "" are equivalent empty
        # values that can differ between in-memory defaults and DB-loaded
        # values. Treat them as unchanged.
        if hasattr(current, "name") and hasattr(new, "name"):
            return (current.name or "") != (new.name or "")
        return True
    return False


@receiver(pre_save, sender=Study)
def check_modification_of_approved_study(
    sender, instance, raw, using, update_fields, **kwargs
):
    """
    Puts study back in "rejected" state if study is modified after it's already been approved.
    Leaves comment for user with explanation.
    """
    approved_states = ["approved", "active", "paused", "deactivated"]
    study_in_db = Study.objects.filter(pk=instance.id).first()
    if not study_in_db:
        return
    if instance.state not in approved_states:
        return

    field_transitions = {
        field: (getattr(study_in_db, field), getattr(instance, field))
        for field in Study.MONITORING_FIELDS
    }

    build_changed_metadata = update_fields is not None and "metadata" in update_fields

    important_fields_changed = any(
        _field_is_changed(field, current, new, build_changed_metadata)
        for field, (current, new) in field_transitions.items()
    )

    if important_fields_changed:
        instance.state = "rejected"
        instance.comments = "Your study has been modified following approval.  You must resubmit this study to get it approved again."
        # Don't store a user because it's confusing unless that person is actually the one who made the change,
        # and we don't have access to who made the change from this signal.
        StudyLog.objects.create(action="rejected", study=instance)


@receiver(post_save, sender=Study)
def create_study_groups(sender, **kwargs):
    """
    Create groups for newly created Study instances. We only
    run on study creation to avoid having to check for existence
    on each call to Study.save.
    """
    study, created = kwargs["instance"], kwargs["created"]
    if created:
        create_groups_for_instance(
            study, StudyGroup, Group, Permission, StudyGroupObjectPermission
        )


@receiver(pre_save, sender=Study)
def remove_old_lab_researchers(sender, instance, **kwargs):
    """
    If changing the lab of a study, remove any researchers who are not in the
    new lab from all study access groups.
    """
    study_in_db = Study.objects.filter(pk=instance.id).first()
    if not study_in_db:
        return
    old_lab = study_in_db.lab
    # When cloning, fks have been emptied so there's no previous lab
    if old_lab:
        new_lab = instance.lab
        if old_lab.pk != new_lab.pk:
            new_lab_researchers = new_lab.researchers.all()
            for group in instance.all_study_groups():
                for user in group.user_set.all():
                    if user not in new_lab_researchers:
                        group.user_set.remove(user)


class ResponseApiManager(models.Manager):
    """Overrides to enable the display name."""

    def get_queryset(self):
        return super().get_queryset().select_related("child", "child__user")


class Response(models.Model):
    PAYMENT_STATUS_CHOICES = Choices(
        ("", _("")),
        ("review", _("Needs review")),
        ("to_pay", _("To pay")),
        ("do_not_pay", _("Do not pay")),
        ("paid", _("Paid")),
    )
    SESSION_STATUS_CHOICES = Choices(
        ("", _("")),
        ("to_schedule", _("To schedule")),
        ("scheduled", _("Scheduled")),
        ("session_attended", _("Session attended")),
        ("session_complete", _("Session complete")),
        ("follow_up", _("Follow up")),
        ("communication_complete", _("Communication complete")),
        ("withdrawn_closed", _("Withdrawn or closed")),
    )
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    study = models.ForeignKey(
        Study, on_delete=models.PROTECT, related_name="responses"
    )  # Integrity constraints will also prevent deleting study that has responses
    completed = models.BooleanField(default=False)
    completed_consent_frame = models.BooleanField(default=False)
    survey_consent = models.BooleanField(default=False)
    exp_data = models.JSONField(default=dict)
    conditions = models.JSONField(default=dict)
    sequence = ArrayField(models.CharField(max_length=128), blank=True, default=list)
    date_modified = models.DateTimeField(auto_now=True)
    date_created = models.DateTimeField(auto_now_add=True)
    global_event_timings = models.JSONField(default=dict)
    # For now, don't allow deleting Child still associated with responses. If we need to
    # delete all data on parent request, delete the associated responses manually. May want
    # to be able to keep some minimal info about those responses though (e.g. #, # unique
    # users they came from).
    child = models.ForeignKey(Child, on_delete=models.PROTECT, related_name="responses")
    is_preview = models.BooleanField(default=False)
    demographic_snapshot = models.ForeignKey(
        DemographicData, on_delete=models.SET_NULL, null=True
    )  # Allow deleting a demographic snapshot even though a response points to it
    objects = models.Manager()
    related_manager = ResponseApiManager()
    study_type = models.ForeignKey(
        StudyType, on_delete=models.PROTECT, default=StudyType.default_pk
    )
    recording_method = models.CharField(max_length=50, null=True, default="pipe")
    eligibility = ArrayField(
        models.CharField(max_length=100, choices=ResponseEligibility.choices),
        blank=True,
        default=list,
    )
    # Researcher-editable fields
    researcher_payment_status = models.CharField(
        choices=PAYMENT_STATUS_CHOICES, max_length=10, blank=True
    )
    researcher_session_status = models.CharField(
        choices=SESSION_STATUS_CHOICES, max_length=22, blank=True
    )
    researcher_star = models.BooleanField(default=False)
    is_tallied = models.BooleanField(default=False)
    is_tallied_researcher_override = models.BooleanField(
        null=True, blank=True, default=None
    )
    # When the tally settlement window closed for this response (accounting spec P17).
    # Null means the response is still inside its window and is_tallied is recomputed as
    # usual. Once set, is_tallied is frozen, is_tallied_researcher_override can no longer
    # be changed and consent rulings no longer move the tally. Stamped by
    # studies.settlement.settle_due_responses; never unset.
    tally_settled_at = models.DateTimeField(null=True, blank=True, db_index=True)

    SETTLED_OVERRIDE_ERROR = (
        "The tallied status of this response has settled and can no longer be changed. "
        "Responses settle {days} days after they are created."
    )

    def __str__(self):
        return self.display_name

    class Meta:
        permissions = (
            (
                "view_all_response_data_in_analytics",
                "View all response data in analytics",
            ),
        )
        base_manager_name = "related_manager"

    class JSONAPIMeta:
        resource_name = "responses"
        lookup_field = "uuid"

    def _get_recent_consent_ruling(self):
        return self.consent_rulings.first()

    @cached_property
    def display_name(self):
        return f"{self.date_created.strftime('%c')}; Child({self.child.given_name}); Parent({self.child.user.nickname})"

    @property
    def most_recent_ruling(self):
        """Gets the most recent ruling for a Response/Session.

        XXX: This is EXPENSIVE if not called within the context of a prefetched query set!
        """
        ruling = self._get_recent_consent_ruling()
        return ruling.action if ruling else PENDING

    @property
    def has_valid_consent(self):
        return self.most_recent_ruling == ACCEPTED

    @property
    def pending_consent_judgement(self):
        return self.most_recent_ruling == PENDING

    @property
    def currently_rejected(self):
        return self.most_recent_ruling == REJECTED

    @property
    def most_recent_ruling_comment(self):
        ruling = self._get_recent_consent_ruling()
        return ruling.comments if ruling and ruling.comments else None

    @property
    def comment_or_reason_for_absence(self):
        ruling = self.consent_rulings.first()
        if ruling:
            if ruling.comments:
                return ruling.comments
            else:
                return "No comment on previous ruling."
        else:
            return "No previous ruling."

    @property
    def most_recent_ruling_date(self):
        ruling = self._get_recent_consent_ruling()
        return ruling.created_at.strftime("%Y-%m-%d %H:%M") if ruling else None

    @property
    def most_recent_ruling_arbiter(self):
        ruling = self._get_recent_consent_ruling()
        return ruling.arbiter.get_full_name() if ruling and ruling.arbiter else None

    @property
    def current_consent_details(self):
        return {
            "ruling": self.most_recent_ruling,
            "arbiter": self.most_recent_ruling_arbiter,
            "comment": self.most_recent_ruling_comment,
            "date": self.most_recent_ruling_date,
        }

    @property
    def effective_is_tallied(self) -> bool:
        """Return the effective is_tallied value, using the researcher override if set."""
        if self.is_tallied_researcher_override is not None:
            return self.is_tallied_researcher_override
        return self.is_tallied

    def compute_is_tallied(self) -> bool:
        """Compute the system-defined is_tallied value for this response.

        A response is tallied if:
        - is_preview is False
        - eligibility is "Eligible" or blank/empty (backwards compatibility)

        For internal (non-external) studies, responses must also:
        - completed is True
        - completed_consent_frame is True
        - the most recent consent ruling is not "rejected"

        A settled response (tally_settled_at set) is never recomputed: the stored
        is_tallied is returned unchanged.
        """
        if self.tally_settled_at is not None:
            return self.is_tallied

        if self.is_preview:
            return False

        eligible = (
            not self.eligibility or ResponseEligibility.ELIGIBLE in self.eligibility
        )
        if not eligible:
            return False

        if self.study_type.is_external:
            return True

        if not (self.completed and self.completed_consent_frame):
            return False

        return not self.currently_rejected

    def exit_frame_properties(self, property):
        if self.study_type.is_ember_frame_player:
            return self.exit_frame_properties_efp(property)
        elif self.study_type.is_jspsych:
            return self.exit_frame_properties_jspsych(property)

    def exit_frame_properties_efp(self, property):
        exit_frame_values = [
            f.get(property, None)
            for f in self.exp_data.values()
            if isinstance(f, dict) and f.get("frameType", None) == "EXIT"
        ]
        if exit_frame_values and exit_frame_values != [None]:
            return exit_frame_values[-1]
        else:
            return None

    def exit_frame_properties_jspsych(self, property):
        exit_frame_filter_fn = (
            lambda x: isinstance(x, dict) and x.get("chs_type") == "exit"
        )
        exit_frame_filter = filter(exit_frame_filter_fn, self.exp_data)
        exit_frame_list = list(exit_frame_filter)

        if exit_frame_list:
            return exit_frame_list[-1]["response"].get(property)
        else:
            return None

    @property
    def withdrawn(self):
        return bool(self.exit_frame_properties("withdrawal"))

    @property
    def databrary(self):
        return self.exit_frame_properties("databraryShare")

    @property
    def privacy(self):
        return self.exit_frame_properties("useOfMedia")

    @property
    def parent_feedback(self):
        return self.exit_frame_properties("feedback")

    @property
    def birthdate_difference(self):
        """Difference between birthdate on exit survey (if any) and registered child's birthday."""
        exit_survey_birthdate = self.exit_frame_properties("birthDate")
        registered_birthdate = self.child.birthday
        if exit_survey_birthdate and registered_birthdate:
            try:
                return (
                    datetime.strptime(exit_survey_birthdate[:10], "%Y-%m-%d").date()
                    - self.child.birthday
                ).days
            except (ValueError, TypeError):
                return None
        else:
            return None

    @property
    def normalized_exp_data(self):
        # Where study type is jspsych, convert experiment data to resemble EFP exp data.
        if self.study_type.is_jspsych:
            return {key: value for key, value in zip(self.sequence, self.exp_data)}
        else:
            return self.exp_data

    def generate_videos_from_events(self):
        """Creates the video containers/representations for this given response.

        We should only really invoke this as part of a migration as of right now (2/8/2019),
        but it's quite possible we'll have the need for dynamic upsertion later.
        """

        seen_ids = set()
        video_objects = []

        # Using a constructive approach here, but with an ancillary seen_ids list b/c Django models without
        # primary keys are unhashable.
        for frame_id, event_data in self.exp_data.items():
            if event_data.get("videoList", None) and event_data.get("videoId", None):
                # We've officially captured video here!
                events = event_data.get("eventTimings", [])
                for event in events:
                    video_id = event["videoId"]
                    pipe_name = event["pipeId"]  # what we call "ID" they call "name"
                    if (
                        video_id not in seen_ids
                        and pipe_name
                        and event["streamTime"] > 0
                    ):
                        # Try looking for the regular ID first.
                        file_obj = S3_RESOURCE.Object(
                            settings.BUCKET_NAME, f"{video_id}.mp4"
                        )
                        try:
                            response = file_obj.get()
                        except ClientError:
                            try:  # If that doesn't work, use the pipe name.
                                file_obj = S3_RESOURCE.Object(
                                    settings.BUCKET_NAME, f"{pipe_name}.mp4"
                                )
                                response = file_obj.get()
                            except ClientError:
                                logger.warning(
                                    f"could not find {video_id} or {pipe_name} in S3!"
                                )
                                continue
                        # Read first 32 bytes from streaming body (file header) to get actual filetype.
                        streaming_body = response["Body"]
                        file_header_buffer: bytes = streaming_body.read(32)
                        file_info = fleep.get(file_header_buffer)
                        streaming_body.close()

                        video_objects.append(
                            Video(
                                pipe_name=pipe_name,
                                created_at=date_parser.parse(event["timestamp"]),
                                date_modified=response["LastModified"],
                                #  Can't get the *actual* pipe id property, it's in the webhook payload...
                                frame_id=frame_id,
                                full_name=f"{video_id}.{file_info.extension[0]}",
                                study=self.study,
                                response=self,
                                is_consent_footage=event_data.get("frameType", None)
                                == "CONSENT",
                            )
                        )
                        seen_ids.add(video_id)

        return Video.objects.bulk_create(video_objects)

    @property
    def is_tally_settled(self) -> bool:
        """Whether this instance was settled when it was loaded. For display only: it may be stale,
        so anything that writes must check the DB (see _settled_state_in_db)."""
        return self.tally_settled_at is not None

    def _settled_state_in_db(self):
        """Return the stored settlement state if this response is settled in the DB, else None.

        Read from the DB rather than trusting this instance, because the nightly settlement
        job may have stamped the row after this instance was loaded.
        """
        if self._state.adding or self.pk is None:
            return None
        return (
            Response.objects.filter(pk=self.pk, tally_settled_at__isnull=False)
            .values("tally_settled_at", "is_tallied", "is_tallied_researcher_override")
            .first()
        )

    def _check_override_not_changed_after_settlement(self, settled):
        if (
            settled is not None
            and self.is_tallied_researcher_override
            != settled["is_tallied_researcher_override"]
        ):
            raise ValidationError(
                {
                    "is_tallied_researcher_override": self.SETTLED_OVERRIDE_ERROR.format(
                        days=settings.ACCOUNTING_TALLY_SETTLEMENT_DAYS
                    )
                },
                code="tally_settled",
            )

    def clean(self):
        super().clean()
        self._check_override_not_changed_after_settlement(self._settled_state_in_db())

    def save(self, *args, **kwargs):
        """Override save to set eligibility value and protect settled tallied status."""
        if self._state.adding is True:
            # only set the eligibility value when the response is first being created, not when it is being updated later
            self.eligibility = get_eligibility_for_response(self.child, self.study)
        else:
            # Get settled state from DB in case the POST/PATCH data is stale
            settled = self._settled_state_in_db()
            if settled is not None:
                update_fields = kwargs.get("update_fields")
                # Check to see if this save will modify is_tallied_researcher_override,
                # either because all fields will be written (.save() is called without update_fields)
                # or because is_tallied_researcher_override was included in .save(update_fields=[...]).
                if (
                    update_fields is None
                    or "is_tallied_researcher_override" in update_fields
                ):
                    self._check_override_not_changed_after_settlement(settled)
                # A stale instance (loaded before the settlement job stamped the row) must
                # not write the stamp or the frozen tally back to their old values.
                # Explicitly set these fields to their values retrieved from the DB.
                self.tally_settled_at = settled["tally_settled_at"]
                self.is_tallied = settled["is_tallied"]
        super(Response, self).save(*args, **kwargs)


@receiver(post_save, sender=Response)
def take_action_on_exp_data(sender, instance, created, **kwargs):
    """Performs post-save actions based on the current frame.

    For now, this just includes deleting videos for withdrawn videos.
    """
    response = instance  # Aliasing because instance is hooked as a kwarg.

    if response.study.study_type.is_external:
        # External studies: check if study has reached max responses and, if so, pause the study and email researchers.
        response.study.check_and_pause_if_at_max_responses(send_researcher_email=True)
    elif created or not response.sequence:
        return
    else:
        dispatch_frame_action(response)

    # Internal studies: if response is complete, check if this study has reached max responses and, if so, pause the study and email researchers.
    if response.completed:
        response.study.check_and_pause_if_at_max_responses(send_researcher_email=True)


class FeedbackApiManager(models.Manager):
    """Prefetch all the things."""

    def get_queryset(self):
        """Prefetch things that matter."""
        return (
            super()
            .get_queryset()
            .select_related("researcher")
            .prefetch_related(
                models.Prefetch(
                    "response",
                    queryset=Response.objects.select_related("child", "child__user"),
                )
            )
        )


class Feedback(models.Model):
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    response = models.ForeignKey(
        Response, on_delete=models.CASCADE, related_name="feedback"
    )  # When deleting a Response, also delete any associated feedback
    researcher = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    comment = models.TextField()

    objects = models.Manager()  # Set a default
    related_manager = FeedbackApiManager()

    def __str__(self):
        return f"<Feedback: on {self.response} by {self.researcher}>"

    class Meta:
        permissions = (("can_view_feedback", "Can View Feedback"),)
        base_manager_name = "related_manager"

    class JSONAPIMeta:
        resource_name = "responses"
        lookup_field = "uuid"


class StudyLog(models.Model):
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    action = models.CharField(max_length=128, db_index=True)
    extra = models.JSONField(null=True)
    study = models.ForeignKey(
        Study,
        on_delete=models.CASCADE,  # If a study is deleted, delete its logs also
        related_name="logs",
        related_query_name="logs",
    )

    def __str__(self):
        return f"<StudyLog: {self.action} on {self.study.name} at {self.created_at}"  # noqa

    class JSONAPIMeta:
        resource_name = "study-logs"
        lookup_field = "uuid"

    class Meta:
        indexes = [models.Index(fields=("study", "action"))]


class Video(models.Model):
    """Metadata abstraction to capture information on videos."""

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    s3_timestamp = models.DateTimeField()
    pipe_name = models.CharField(max_length=255, unique=True, blank=False, null=True)
    pipe_numeric_id = models.IntegerField(
        null=True
    )  # Sad that we don't keep this metadata elsewhere...
    frame_id = models.CharField(max_length=255, blank=False)
    full_name = models.CharField(
        max_length=255, blank=False, unique=True, db_index=True
    )
    study = models.ForeignKey(Study, on_delete=models.PROTECT, related_name="videos")
    response = models.ForeignKey(
        Response, on_delete=models.CASCADE, related_name="videos"
    )  # If a response is deleted, also delete related videos
    is_consent_footage = models.BooleanField(default=False, db_index=True)

    @classmethod
    def check_and_parse_pipe_payload(cls, pipe_payload: str):
        """Confirm that pipe payload is in expected format and extract study, response, etc."""
        consent_type_label = "consent-"
        marked_as_consent = pipe_payload.startswith(consent_type_label)
        if marked_as_consent:
            pipe_payload = pipe_payload[len(consent_type_label) :]

        try:
            _, study_uuid, frame_id, response_uuid, timestamp, _ = pipe_payload.split(
                "_"
            )
        except ValueError:
            logger.error(
                f"Could not parse video filename {pipe_payload} to extract study and response"
            )
            raise

        try:
            study = Study.objects.get(uuid=study_uuid)
        except Study.DoesNotExist as ex:
            logger.error(f"Study with uuid {study_uuid} does not exist. {ex}")
            raise

        try:
            response = Response.objects.get(uuid=response_uuid)
        except Response.DoesNotExist as ex:
            logger.error(f"Response with uuid {response_uuid} does not exist. {ex}")
            raise

        return marked_as_consent, pipe_payload, study, frame_id, response, timestamp

    @classmethod
    def from_pipe_payload(cls, pipe_response_dict: dict):
        """Factory method for use in the Pipe webhook.

        Note that this is taking over previous attachment_helpers functionality, which means that it's doing the
        file renaming as well. Keeping this logic inline makes more sense because it's the only place where we do it.
        """

        data = pipe_response_dict["data"]

        # Confirm payload is in expected format and references real study, response - errors if not and will not rename
        (
            marked_as_consent,
            pipe_payload,
            study,
            frame_id,
            response,
            timestamp,
        ) = cls.check_and_parse_pipe_payload(data["payload"])

        old_pipe_name = f"{data['videoName']}.{data['type'].lower()}"
        new_full_name = f"{pipe_payload}.{data['type'].lower()}"
        throwaway_jpg_name = f"{data['videoName']}.jpg"

        # No way to directly rename in boto3, so copy and delete original (this is dumb, but let's get it working)
        try:  # Create a copy with the correct new name, if the original exists. Could also
            # wait until old_name_full exists using orig_video.wait_until_exists()
            S3_RESOURCE.Object(settings.BUCKET_NAME, new_full_name).copy_from(
                CopySource=(settings.BUCKET_NAME + "/" + old_pipe_name)
            )
        except ClientError:  # old_name_full not found!
            logger.error(
                f"Amazon S3 couldn't find the video for Pipe ID {old_pipe_name} in bucket {settings.BUCKET_NAME}"
            )
            raise
        else:  # Go on to remove the originals
            orig_video = S3_RESOURCE.Object(settings.BUCKET_NAME, old_pipe_name)
            orig_video.delete()
            # remove the .jpg thumbnail.
            S3_RESOURCE.Object(settings.BUCKET_NAME, throwaway_jpg_name).delete()

        # Determine whether this is consent footage based on payload and/or response data.
        # TODO: move to only using payload info about whether this is consent footage. We only have frame data in
        # exp_data once that's saved to the db after completing the frame, whereas the video may be uploaded sooner
        # (especially for consent videos which are reviewed by the participant). To avoid this race condition newer
        # versions of the frameplayer send a payload marked 'consent-<videoname>' for consent videos. See
        # https://github.com/lookit/lookit-api/issues/598. However, we don't want to remove the check for frameType
        # before everyone's using a recent version of the frameplayer that marks consent footage in the payload,
        # as then NOTHING would get marked as consent footage in those studies - whereas the current solution works
        # >95% of the time.
        is_consent_footage = (
            marked_as_consent
            or isinstance(response.exp_data.get(frame_id), dict)
            and response.exp_data[frame_id].get("frameType", "") == "CONSENT"
        )

        # Once we've completed the renaming, create our db object referencing it
        return cls.objects.create(
            pipe_name=old_pipe_name,
            pipe_numeric_id=data["id"],
            s3_timestamp=datetime.fromtimestamp(int(timestamp) / 1000, tz=timezone.utc),
            frame_id=frame_id,
            full_name=new_full_name,
            study=study,
            response=response,
            is_consent_footage=is_consent_footage,
        )

    @cached_property
    def filename(self):
        """Alias."""
        return self.full_name

    @cached_property
    def s3_object(self):
        return S3_RESOURCE.Object(settings.BUCKET_NAME, self.full_name)

    @cached_property
    def display_name(self):
        return f"Response({self.full_name.split('_')[3][:8]})"

    @cached_property
    def study_type_is_jspsych(self):
        return self.study.study_type.is_jspsych

    @property
    def download_url(self):
        return get_url(
            self.full_name,
            self.recording_method_is_pipe,
            self.study_type_is_jspsych,
            True,
        )

    @property
    def view_url(self):
        return get_url(
            self.full_name,
            self.recording_method_is_pipe,
            self.study_type_is_jspsych,
            False,
        )

    @property
    def recording_method_is_pipe(self):
        recording_method = self.response.recording_method
        return (
            self.response.study_type.is_ember_frame_player
            and recording_method
            and str.lower(recording_method) == "pipe"
        )

    @property
    def recording_method_is_recordrtc(self):
        recording_method = self.response.recording_method
        return (
            self.response.study_type.is_ember_frame_player
            and recording_method
            and str.lower(recording_method) == "recordrtc"
        )


@receiver(pre_delete, sender=Video)
def delete_video_on_s3(sender, instance, using, **kwargs):
    """Delete video from S3 when deleting Video object.

    Do this in a pre_delete hook rather than a custom delete function because this will
    be called when cascading deletion from responses."""
    video_in_pipe_bucket = instance.recording_method_is_pipe
    study_type_is_jspsych = instance.study_type_is_jspsych
    delete_video_from_cloud.apply_async(
        args=(instance.full_name, video_in_pipe_bucket, study_type_is_jspsych),
        countdown=60 * 60 * 24 * 7,
    )  # Delete after 1 week.


class ConsentRuling(models.Model):
    """A consent ruling for a given response."""

    RULINGS = Choices(*CONSENT_RULINGS)

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    action = models.CharField(max_length=100, choices=RULINGS, db_index=True)
    response = models.ForeignKey(
        Response, on_delete=models.CASCADE, related_name="consent_rulings"
    )  # If a response is deleted, also delete related consent rulings.
    arbiter = models.ForeignKey(
        User, on_delete=models.SET_NULL, related_name="consent_rulings", null=True
    )  # If a user is deleted, keep their previous consent rulings
    comments = models.TextField(null=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=("response", "action")),
            models.Index(fields=("response", "arbiter")),
        ]

    def __str__(self):
        return f"<{self.arbiter.get_short_name()}: {self.action} {self.response} @ {self.created_at:%c}>"


@receiver(post_save, sender=Response)
def update_is_tallied_on_response_save(sender, instance, update_fields, **kwargs):
    """Recompute is_tallied whenever a Response is saved.

    Uses .update() instead of .save() to avoid re-triggering this signal.
    Skips recomputation if this save was itself only updating is_tallied.
    Skips settled responses: their tallied status is frozen (accounting spec P17).
    """
    if update_fields is not None and update_fields == frozenset({"is_tallied"}):
        return
    if instance.tally_settled_at is not None:
        return
    new_value = instance.compute_is_tallied()
    if instance.is_tallied != new_value:
        # Filtering on tally_settled_at__isnull makes this a no-op if the settlement job
        # stamped the row concurrently.
        updated = Response.objects.filter(
            pk=instance.pk, tally_settled_at__isnull=True
        ).update(is_tallied=new_value)
        if not updated:
            return
        instance.is_tallied = new_value
        instance.study.check_and_pause_if_at_max_responses(send_researcher_email=True)
        if instance.effective_is_tallied:
            instance.study.check_and_pause_if_out_of_points()


@receiver(post_save, sender=ConsentRuling)
def update_is_tallied_on_consent_ruling_save(sender, instance, **kwargs):
    """Recompute is_tallied for the related Response when a ConsentRuling is saved.

    Use .update() instead of .save() when setting Response is_tallied to avoid triggering the Response post-save signals.

    A ruling on a SETTLED response is deliberately ignored here. This is not a bug.
    The ConsentRuling itself is still saved, because it is a real fact about the session
    and belongs in the consent history, but once the settlement window has closed
    (settings.ACCOUNTING_TALLY_SETTLEMENT_DAYS after date_created) the tallied status is
    frozen (accounting spec P17). Letting a late ruling move is_tallied would silently
    change counts and charges that have already been reported; after settlement, a
    mistake is corrected explicitly by site staff, not by flipping is_tallied.
    """
    response = instance.response
    if response.tally_settled_at is not None:
        # Settled: the ruling is recorded but does not move the tally. See docstring.
        return
    old_value = response.is_tallied
    new_value = response.compute_is_tallied()
    # The instance may be stale: the settlement job may have stamped the row since it was
    # loaded. Filtering on tally_settled_at__isnull makes the update a no-op in that case,
    # for the same reason as the early return above.
    updated = Response.objects.filter(
        pk=response.pk, tally_settled_at__isnull=True
    ).update(is_tallied=new_value)
    if not updated:
        return
    response.is_tallied = new_value
    if old_value != new_value:
        response.study.check_and_pause_if_at_max_responses(send_researcher_email=True)
        if response.effective_is_tallied:
            response.study.check_and_pause_if_out_of_points()
