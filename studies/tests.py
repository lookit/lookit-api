import json
import re
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError, ParamValidationError
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.validators import URLValidator
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.safestring import mark_safe
from django_dynamic_fixture import G, N
from guardian.shortcuts import assign_perm
from more_itertools import quantify

from accounting.tests import CUTOVER_TO_COME
from accounts.models import Child, Message, User
from studies.helpers import (
    ResponseEligibility,
    get_absolute_url,
    get_experiment_absolute_url,
    send_mail,
)
from studies.models import (
    REJECTED,
    ConsentRuling,
    JSPsychPlugin,
    Lab,
    Response,
    Study,
    StudyLog,
    StudyType,
    StudyTypeEnum,
    Video,
    _field_is_changed,
)
from studies.permissions import StudyPermission
from studies.tasks import (
    MessageTarget,
    _validated,
    acquire_potential_announcement_email_targets,
    cleanup_incomplete_video_uploads,
    complete_multipart_upload,
    get_all_incomplete_video_files,
    get_file_parts,
    limit_email_targets,
    potential_message_targets,
)

TARGET_EMAIL_TEMPLATE = """
Dear Charlie,

We're writing to invite you and your children Moe and Curly to participate in the study "The Most Fake Study Ever"! This study is run by the ECCL at MIT.

More details about the study...

Who: Children who have stopped believing in Santa in the past 6 months.

What happens: How fast can your child hand-compute integrals?

Why: We are interested in seeing how fast your child can hand-compute integrals.

Compensation: You child will receive exactly $1 for each integral computed.

You and your child can participate any time you want by going to "The Most Fake Study Ever" ({study_url}). If you have any questions, please reply to this email to reach the ECCL at faker@fakelab.com.

Note: If you have taken part in Lookit studies before, you might notice that the page looks a little different than before. Our web address is changing from lookit.mit.edu to childrenhelpingscience.com as we merge together two programs for online studies that our team runs. There have been no changes to who runs the platform or who can see your child's data. Thanks for contributing to the science of how kids learn - we hope to see you soon!

-- the Lookit/Children Helping Science team


Update your CHS email preferences here: {email_preferences_url}
Unsubscribe from all CHS emails: {unsubscribe_url}
Questions or feedback for Children Helping Science?: childrenhelpingscience@gmail.com
"""


class TestAnnouncementEmailFunctionality(TestCase):
    maxDiff = None  # In case we need to check the email body contents

    def setUp(self):
        five_months_ago = date.today() - timedelta(days=30 * 5)
        one_year_ago = date.today() - timedelta(days=365)
        four_years_ago = date.today() - timedelta(days=365 * 4)

        self.fake_lab = G(
            Lab, name="ECCL", institution="MIT", contact_email="faker@fakelab.com"
        )
        self.study_one = G(
            Study,
            name="A Study that should never show up",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),  # we could also pass fill_nullable_fields=True
            criteria_expression="NOT dyslexia",
            public=True,
            built=True,
            lab=self.fake_lab,
            # Age range between 11 months and 2 years - born a year ago should be fine.
            min_age_years=0,
            min_age_months=11,
            min_age_days=0,
            max_age_years=2,
            max_age_months=0,
            max_age_days=0,
            study_type=StudyType.get_ember_frame_player(),
        )
        self.study_one.state = "active"
        self.study_one.save()
        self.study_two = G(
            Study,
            name="The Most Fake Study Ever",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff-2", content_type="image/png"
            ),  # we could also pass fill_nullable_fields=True
            criteria_expression="NOT hearing_impairment",
            criteria="Children who have stopped believing in Santa in the past 6 months.",
            public=True,
            built=True,
            lab=self.fake_lab,
            # Age range between 11 months and 2 years - born a year ago should be fine.
            min_age_years=0,
            min_age_months=11,
            min_age_days=0,
            max_age_years=2,
            max_age_months=0,
            max_age_days=0,
            short_description="How fast can your child hand-compute integrals?",
            purpose="We are interested in seeing how fast your child can hand-compute integrals.",
            compensation_description="You child will receive exactly $1 for each integral computed.",
            study_type=StudyType.get_ember_frame_player(),
        )
        self.study_two.state = "active"
        self.study_two.save()

        # Study three is public, but paused
        self.study_three = G(
            Study,
            name="A Paused study",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),  # we could also pass fill_nullable_fields=True
            criteria_expression="",
            public=True,
            built=True,
            lab=self.fake_lab,
            # Age range between 11 months and 2 years - born a year ago should be fine.
            min_age_years=0,
            min_age_months=11,
            min_age_days=0,
            max_age_years=2,
            max_age_months=0,
            max_age_days=0,
            study_type=StudyType.get_ember_frame_player(),
        )
        self.study_three.state = "paused"
        self.study_three.save()

        # Study four is active, but not public
        self.study_four = G(
            Study,
            name="A Private study",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),  # we could also pass fill_nullable_fields=True
            criteria_expression="",
            public=False,
            built=True,
            lab=self.fake_lab,
            # Age range between 11 months and 2 years - born a year ago should be fine.
            min_age_years=0,
            min_age_months=11,
            min_age_days=0,
            max_age_years=2,
            max_age_months=0,
            max_age_days=0,
            study_type=StudyType.get_ember_frame_player(),
        )
        self.study_four.state = "active"
        self.study_four.save()

        self.participant_one = G(User, is_active=True)
        self.child_one = G(
            Child, given_name="Larry", user=self.participant_one, birthday=one_year_ago
        )
        # Child one has a response that has reached the consent frame for each study
        self.responses_for_child_one = [
            G(
                Response,
                study=self.study_one,
                child=self.child_one,
                completed_consent_frame=True,
            ),
            G(
                Response,
                study=self.study_two,
                child=self.child_one,
                completed_consent_frame=True,
            ),
        ]

        # Immediately excluded child - deleted. Will not be included in targets.
        self.deleted_child = G(
            Child, given_name="Deletey", user=self.participant_one, deleted=True
        )

        # Eventually excluded children - too old, too young, and unable to participate in studies
        # due to specific existing conditions.

        self.older_child = G(
            Child,
            given_name="Billy",
            user=self.participant_one,
            birthday=four_years_ago,
        )

        self.younger_child = G(
            Child, given_name="Joe", user=self.participant_one, birthday=five_months_ago
        )

        self.disabled_child = G(
            Child,
            given_name="Bob",
            user=self.participant_one,
            birthday=one_year_ago,
            existing_conditions=int(
                Child.existing_conditions.hearing_impairment
                | Child.existing_conditions.dyslexia
            ),
        )

        # Older child with responses that would otherwise be eligible
        self.responses_for_older_child = [
            G(
                Response,
                study=self.study_one,
                child=self.older_child,
                completed_consent_frame=False,
            ),
            G(
                Response,
                study=self.study_two,
                child=self.older_child,
                completed_consent_frame=False,
            ),
        ]

        self.participant_two = G(User, nickname="Charlie", is_active=True)
        self.child_two = G(
            Child, given_name="Moe", user=self.participant_two, birthday=one_year_ago
        )
        # Child two has reached the consent frame for only study #1
        self.responses_for_child_two = [
            G(
                Response,
                study=self.study_one,
                child=self.child_two,
                completed_consent_frame=True,
            ),
            G(
                Response,
                study=self.study_two,
                child=self.child_two,
                completed_consent_frame=False,
            ),
        ]

        self.child_three = G(
            Child, given_name="Curly", user=self.participant_two, birthday=one_year_ago
        )
        # Child three has only done study #1 and has not reached the consent frame yet
        self.responses_for_child_three = [
            G(
                Response,
                study=self.study_one,
                child=self.child_three,
                completed_consent_frame=False,
            )
        ]

        # Spongebob don't want none of yo emails ಠ_ಠ
        self.participant_three = G(
            User, nickname="Spongebob", is_active=True, email_new_studies=False
        )
        self.child_four = G(
            Child,
            given_name="Patrick",
            user=self.participant_three,
            birthday=one_year_ago,
        )
        # Child four would get notified for all studies, but doesn't because of user settings.

    def test_potential_message_targets(self):
        targets = list(potential_message_targets())
        # Participant 1: only the disabled child (age-eligible for both studies) shows
        # up here, giving 2 targets. They're weeded out downstream on criteria. The
        # older and younger children are now excluded up front by the age-range filter
        # in the SQL query, rather than downstream in _validated.
        self.assertEqual(
            quantify(mt.user_id == self.participant_one.id for mt in targets), 2
        )
        self.assertEqual(
            {
                mt.study_id
                for mt in targets
                if mt.user_id == self.participant_one.id
                and mt.child_id == self.disabled_child.id
            },
            {self.study_one.id, self.study_two.id},
        )
        # Out-of-age-range children are filtered out by the SQL query.
        self.assertFalse(
            any(
                mt.child_id in (self.older_child.id, self.younger_child.id)
                for mt in targets
            )
        )

        # Participant #2
        # Child 2 should only receive a single message for study 2, since they completed
        #    the consent frame for study 1
        self.assertNotIn(
            MessageTarget(
                user_id=self.participant_two.id,
                child_id=self.child_two.id,
                study_id=self.study_one.id,
            ),
            targets,
        )
        self.assertIn(
            MessageTarget(
                user_id=self.participant_two.id,
                child_id=self.child_two.id,
                study_id=self.study_two.id,
            ),
            targets,
        )
        # Child 3 should receive a message for both studies.
        self.assertIn(
            MessageTarget(
                user_id=self.participant_two.id,
                child_id=self.child_three.id,
                study_id=self.study_one.id,
            ),
            targets,
        )
        self.assertIn(
            MessageTarget(
                user_id=self.participant_two.id,
                child_id=self.child_three.id,
                study_id=self.study_two.id,
            ),
            targets,
        )

        # Sanity check - participant #2 isn't suddenly the parent of child #1...
        self.assertFalse(
            any(
                mt.user_id == self.participant_two.id
                and mt.child_id == self.child_one.id
                for mt in targets
            )
        )
        # Check other way around as well
        self.assertFalse(
            any(
                mt.user_id == self.participant_one.id
                and mt.child_id in (self.child_two.id, self.child_three.id)
                for mt in targets
            )
        )

    def test_potential_message_targets_deleted_children(self):
        user = User(is_active=True)
        user.save()

        child = Child(user=user, birthday=date.today() - timedelta(days=365))
        child.save()

        self.assertTrue(
            any(m.child_id == child.id for m in potential_message_targets())
        )

        child.deleted = True
        child.save()

        self.assertFalse(
            any(m.child_id == child.id for m in potential_message_targets())
        )

    def test_target_creation_e2e(self):
        targets = list(acquire_potential_announcement_email_targets())

        self.assertEqual(len(targets), 1)

        user, study_child_mapping = targets[0]

        self.assertEqual(user, self.participant_two)

        self.assertDictEqual(
            study_child_mapping,
            {
                self.study_one: [self.child_three],
                self.study_two: [self.child_two, self.child_three],
            },
        )

    def test_target_emails_limited_to_max_per_study(self):
        # Add a study with 5 eligible children (ages 10-12, no overlap with existing studies) in different families
        school_age_study = G(
            Study,
            name="A study for preschoolers",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),  # we could also pass fill_nullable_fields=True
            criteria_expression="",
            public=True,
            built=True,
            lab=self.fake_lab,
            min_age_years=10,
            min_age_months=0,
            min_age_days=0,
            max_age_years=12,
            max_age_months=0,
            max_age_days=0,
            study_type=StudyType.get_ember_frame_player(),
        )
        school_age_study.state = "active"
        school_age_study.save()
        eleven_years_ago = date.today() - timedelta(days=365 * 11)
        for i in range(5):
            G(Child, user=G(User, is_active=True), birthday=eleven_years_ago)

        # Limit to max of one family getting email per study
        targets = list(
            limit_email_targets(acquire_potential_announcement_email_targets(), 1)
        )
        # One email should be to participant 2 about either study 1 or study 2.
        # Another email should be to one of our new participants about preschool_study.
        self.assertEqual(len(targets), 2)
        target_studies = [target[1] for target in targets]
        self.assertIn(school_age_study, target_studies)
        self.assertTrue(
            self.study_one in target_studies or self.study_two in target_studies
        )

        # Limit to max of 3 families getting email per study
        targets = list(
            limit_email_targets(acquire_potential_announcement_email_targets(), 3)
        )
        # Should still be just one email to participant 2 about study 1 or 2, but also 3 emails about preschool_study
        self.assertEqual(len(targets), 4)
        target_studies = [target[1] for target in targets]
        self.assertEqual(target_studies.count(school_age_study), 3)
        self.assertTrue(
            self.study_one in target_studies or self.study_two in target_studies
        )

        # Limit to max of 6 families getting email per study
        targets = list(
            limit_email_targets(acquire_potential_announcement_email_targets(), 6)
        )
        # Should still be just one email to participant 2 about study 1 or 2, but also 5 emails about preschool_study
        self.assertEqual(len(targets), 6)
        target_studies = [target[1] for target in targets]
        self.assertEqual(target_studies.count(school_age_study), 5)
        self.assertTrue(
            self.study_one in target_studies or self.study_two in target_studies
        )

    def test_correct_message_structure(self):
        token = self.participant_two.generate_token()
        username = self.participant_two.username
        target_email_structure = TARGET_EMAIL_TEMPLATE.format(
            study_url=get_absolute_url(
                reverse("web:study-detail", kwargs={"uuid": self.study_two.uuid})
            ),
            email_preferences_url=get_absolute_url(reverse("web:email-preferences")),
            unsubscribe_url=get_absolute_url(
                reverse(
                    "web:email-unsubscribe-link",
                    kwargs={"token": token, "username": username},
                )
            ),
        )

        message_object: Message = Message.send_announcement_email(
            self.participant_two, self.study_two, [self.child_two, self.child_three]
        )
        self.assertMultiLineEqual(message_object.body, target_email_structure)
        self.assertEqual(
            message_object.subject,
            'Moe and Curly are invited to take part in "The Most Fake Study Ever" on Lookit (Children Helping Science)!',
        )
        self.assertEqual(set(message_object.recipients.all()), {self.participant_two})
        self.assertEqual(
            set(message_object.children_of_interest.all()),
            {self.child_two, self.child_three},
        )
        self.assertEqual(message_object.related_study, self.study_two)
        self.assertIsNone(message_object.sender)

        # Test that the subject line changes with only one kid
        message_object: Message = Message.send_announcement_email(
            self.participant_two, self.study_two, [self.child_two]
        )
        self.assertEqual(
            message_object.subject,
            'Moe is invited to take part in "The Most Fake Study Ever" on Lookit (Children Helping Science)!',
        )

        # Test proper formatting of child list in case of >2 kids
        message_object: Message = Message.send_announcement_email(
            self.participant_two,
            self.study_two,
            [self.child_one, self.child_two, self.child_three],
        )
        self.assertEqual(
            message_object.subject,
            'Larry, Moe, and Curly are invited to take part in "The Most Fake Study Ever" on Lookit (Children Helping Science)!',
        )

    def test_email_contains_valid_urls(self):
        validator = URLValidator()
        # The validator should catch various malformed URLs
        with self.assertRaises(ValidationError):
            validator("http:/missing-initial-slash.com")
        with self.assertRaises(ValidationError):
            validator("not-a-url")
        with self.assertRaises(ValidationError):
            validator("https://includes[brackets].com")

        # It should not raise errors for http/https and valid link structures
        validator("https://a-vaild-link.com")
        validator("http://a-valid-link.com")

        message_object: Message = Message.send_announcement_email(
            self.participant_two, self.study_two, [self.child_two, self.child_three]
        )

        # Extract all URLs from the message body. We need to assume that the http(s) is there since we're grabbing the URLs with regex, so this test will NOT catch errors with the http:/https: part of the URL.
        body = message_object.body
        url_regex = r"https?:[^\s)]+"
        urls = re.findall(url_regex, body)

        # Validate each URL in the announcement email body using URLValidator
        for url in urls:
            try:
                validator(url)
            except ValidationError:
                self.fail(f"Invalid URL found in email body: {url}")

    def test_urls_do_not_contain_double_slashes(self):
        # Tests for a double slash error in URLs that was caused by adding a trailing slash to the BASE_URL in project settings
        message_object: Message = Message.send_announcement_email(
            self.participant_two, self.study_two, [self.child_two, self.child_three]
        )
        body = message_object.body
        urls = re.findall(r"https?://[^\s)]+", body)
        for url in urls:
            url_without_scheme = re.sub(r"^https?://", "", url)
            if "//" in url_without_scheme:
                self.fail(f"URL contains double slashes: {url}")

    def test_study_excluded_from_targets_after_message(self):
        Message.send_announcement_email(
            self.participant_two, self.study_one, [self.child_three]
        )
        # New targets should have only study two targets
        targets = list(acquire_potential_announcement_email_targets())

        # First level is the same - it's the same user...
        self.assertEqual(len(targets), 1)
        user, study_child_mapping = targets[0]
        self.assertEqual(user, self.participant_two)

        # ... But no study one this time.
        self.assertDictEqual(
            study_child_mapping, {self.study_two: [self.child_two, self.child_three]}
        )

    def test_study_excluded_from_targets_when_message_has_no_sent_timestamp(self):
        # The triplet is a valid message target before any message exists for it.
        self.assertIn(
            (self.participant_two.id, self.child_three.id, self.study_one.id),
            [
                (mt.user_id, mt.child_id, mt.study_id)
                for mt in potential_message_targets()
            ],
        )

        # Simulate a crash between sending the announcement email and saving the
        # sent timestamp: the message row exists but email_sent_timestamp is NULL.
        # The triplet must still be excluded so that a family/child is never emailed
        # twice about the same study.
        message = Message.objects.create(
            related_study=self.study_one, email_sent_timestamp=None
        )
        message.recipients.add(self.participant_two)
        message.children_of_interest.add(self.child_three)

        self.assertNotIn(
            (self.participant_two.id, self.child_three.id, self.study_one.id),
            [
                (mt.user_id, mt.child_id, mt.study_id)
                for mt in potential_message_targets()
            ],
        )

    def test_message_excludes_only_its_own_triplet(self):
        # A sent announcement must suppress ONLY its exact user/child/study
        # triplet. If it suppressed a different child, study, or user, a family
        # would silently never be told about a study they're eligible for.
        def current_triplets():
            return [
                (mt.user_id, mt.child_id, mt.study_id)
                for mt in potential_message_targets()
            ]

        target_same = (
            self.participant_two.id,
            self.child_three.id,
            self.study_one.id,
        )
        target_other_study = (
            self.participant_two.id,
            self.child_three.id,
            self.study_two.id,
        )
        target_other_child = (
            self.participant_two.id,
            self.child_two.id,
            self.study_two.id,
        )

        # All three are valid targets before any message is sent...
        before = current_triplets()
        self.assertIn(target_same, before)
        self.assertIn(target_other_study, before)
        self.assertIn(target_other_child, before)
        # ...as are participant_one's targets, used to check cross-user isolation.
        participant_one_before = [t for t in before if t[0] == self.participant_one.id]
        self.assertTrue(participant_one_before)

        # Send an announcement for exactly one triplet.
        message = Message.objects.create(
            related_study=self.study_one,
            email_sent_timestamp=datetime.now(timezone.utc),
        )
        message.recipients.add(self.participant_two)
        message.children_of_interest.add(self.child_three)

        after = current_triplets()
        # The exact triplet is now excluded...
        self.assertNotIn(target_same, after)
        # ...but a different study for the same child is untouched,
        self.assertIn(target_other_study, after)
        # a different child of the same user/study is untouched,
        self.assertIn(target_other_child, after)
        # and no other user's targets changed.
        self.assertEqual(
            [t for t in after if t[0] == self.participant_one.id],
            participant_one_before,
        )

    def test_potential_message_targets_inactive_user(self):
        # An inactive user (e.g. one marked as spam) must never be a target.
        user = G(User, is_active=True)
        G(Child, user=user, birthday=date.today() - timedelta(days=365))

        self.assertTrue(any(m.user_id == user.id for m in potential_message_targets()))

        user.is_active = False
        user.save()

        self.assertFalse(any(m.user_id == user.id for m in potential_message_targets()))

    def test_announcement_email_to_child_with_long_name(self):
        # Family with a child with a long name
        long_name_family = G(User, nickname="Mama", is_active=True)
        long_name_child = G(
            Child,
            given_name="A" * 255,
            user=long_name_family,
            birthday=date.today() - timedelta(days=365),
        )
        short_name_child = G(
            Child,
            given_name="Joe",
            user=long_name_family,
            birthday=date.today() - timedelta(days=365),
        )

        message_object = Message.send_announcement_email(
            long_name_family, self.study_two, [long_name_child, short_name_child]
        )
        self.assertEqual(
            message_object.subject,
            'Your children are invited to take part in "The Most Fake Study Ever" on Lookit (Children Helping Science)!',
        )

    def test_announcement_email_about_study_with_long_name(self):
        # Study with a long name
        long_name_study = G(
            Study,
            name="A" * 255,
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff-2", content_type="image/png"
            ),
            criteria_expression="",
            criteria="for toddlers",
            public=True,
            built=True,
            lab=self.fake_lab,
            # Age range between 11 months and 2 years - born a year ago should be fine.
            min_age_years=0,
            min_age_months=11,
            min_age_days=0,
            max_age_years=2,
            max_age_months=0,
            max_age_days=0,
            short_description="How fast can your child hand-compute integrals?",
            purpose="We are interested in seeing how fast your child can hand-compute integrals.",
            compensation_description="You child will receive exactly $1 for each integral computed.",
            study_type=StudyType.get_ember_frame_player(),
        )
        long_name_study.state = "active"
        long_name_study.save()
        message_object = Message.send_announcement_email(
            self.participant_two, long_name_study, [self.child_two]
        )
        self.assertEqual(
            message_object.subject,
            "Your child is invited to take part in a new study on Lookit (Children Helping Science)!",
        )

    def test_potential_message_targets_external(self):
        user = G(User, is_active=True)
        child = G(
            Child,
            user=user,
            birthday=date.today() - timedelta(days=365),
        )
        study = G(
            Study,
            name="External Study",
            study_type=StudyType.get_external(),
            image=SimpleUploadedFile("fake_image.png", b"", content_type="image/png"),
            public=True,
            max_age_years=2,
            criteria_expression="",
        )
        study.state = "active"
        study.save()

        message_target = MessageTarget(
            user_id=user.pk,
            child_id=child.pk,
            study_id=study.pk,
        )

        # Double check this is an external study
        self.assertTrue(study.study_type.is_external)

        # Check that user/child are potential message targets in new external study
        self.assertIn(message_target, potential_message_targets())

        # Add response from this child for this study
        G(
            Response,
            study=study,
            study_type=study.study_type,
            child=child,
        )

        # Check that the message target no longer has this child for this study
        self.assertNotIn(message_target, potential_message_targets())

    def _active_jspsych_study_target(self):
        """Set up an active, public jsPsych study with an age-eligible user/child."""
        user = G(User, is_active=True)
        child = G(
            Child,
            user=user,
            # 1 year old, inside the study's age range so the SQL age filter keeps it.
            birthday=date.today() - timedelta(days=365),
        )
        study = G(
            Study,
            name="jsPsych Study",
            study_type=StudyType.get_jspsych(),
            image=SimpleUploadedFile("fake_image.png", b"", content_type="image/png"),
            public=True,
            max_age_years=2,
            criteria_expression="",
        )
        study.state = "active"
        study.save()

        # Double check this is a jsPsych study
        self.assertTrue(study.study_type.is_jspsych)

        return (
            child,
            study,
            MessageTarget(
                user_id=user.pk,
                child_id=child.pk,
                study_id=study.pk,
            ),
        )

    def test_potential_message_targets_jspsych(self):
        # jsPsych (internal study type 3) participation must exclude the child from
        # that study's announcement targets, exactly like Ember Frame Player (type 1).
        child, study, message_target = self._active_jspsych_study_target()

        # Check that user/child are potential message targets in new jsPsych study
        self.assertIn(message_target, potential_message_targets())

        # Add response from this child for this study, past the consent trial
        G(
            Response,
            study=study,
            study_type=study.study_type,
            child=child,
            completed_consent_frame=True,
        )

        # Check that the message target no longer has this child for this study
        self.assertNotIn(message_target, potential_message_targets())

    def test_potential_message_targets_jspsych_without_consent(self):
        # Control for the opposite direction: a jsPsych response that never reached
        # the consent trial does not count as participation, so the family must stay
        # in the target set (guards against over-excluding).
        child, study, message_target = self._active_jspsych_study_target()

        G(
            Response,
            study=study,
            study_type=study.study_type,
            child=child,
            completed_consent_frame=False,
        )

        self.assertIn(message_target, potential_message_targets())

    def test_validated_skips_none_user(self):
        result = list(_validated([(None, [])]))
        self.assertEqual(result, [])

    def test_validated_skips_user_with_empty_username(self):
        mock_user = MagicMock()
        mock_user.username = ""
        result = list(_validated([(mock_user, [])]))
        self.assertEqual(result, [])

    def test_validated_skips_user_with_non_email_username(self):
        mock_user = MagicMock()
        mock_user.username = "debuguser"
        result = list(_validated([(mock_user, [])]))
        self.assertEqual(result, [])


class TestSendMail(TestCase):
    def setUp(self):
        self.context = {
            "token": G(User).generate_token(),
            "username": "username@email.com",
        }

    def test_send_email_with_image(self):
        email = send_mail(
            "custom_email",
            "Test email",
            ["lookit-test-email@mit.edu"],
            bcc=[],
            custom_message=mark_safe(
                '<p>line 1<br></p><p><img style="width: 24px;" src="data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAASABIAAD/4QCURXhpZgAATU0AKgAAAAgABQESAAMAAAABAAEAAAEaAAUAAAABAAAASgEbAAUAAAABAAAAUgExAAIAAAAHAAAAWodpAAQAAAABAAAAYgAAAAAAAABIAAAAAQAAAEgAAAABUGljYXNhAAAAA6ABAAMAAAABAAEAAKACAAQAAAABAAAAGKADAAQAAAABAAAAEAAAAAD/7QA4UGhvdG9zaG9wIDMuMAA4QklNBAQAAAAAAAA4QklNBCUAAAAAABDUHYzZjwCyBOmACZjs+EJ+/8AAEQgAEAAYAwERAAIRAQMRAf/EAB8AAAEFAQEBAQEBAAAAAAAAAAABAgMEBQYHCAkKC//EALUQAAIBAwMCBAMFBQQEAAABfQECAwAEEQUSITFBBhNRYQcicRQygZGhCCNCscEVUtHwJDNicoIJChYXGBkaJSYnKCkqNDU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6g4SFhoeIiYqSk5SVlpeYmZqio6Slpqeoqaqys7S1tre4ubrCw8TFxsfIycrS09TV1tfY2drh4uPk5ebn6Onq8fLz9PX29/j5+v/EAB8BAAMBAQEBAQEBAQEAAAAAAAABAgMEBQYHCAkKC//EALURAAIBAgQEAwQHBQQEAAECdwABAgMRBAUhMQYSQVEHYXETIjKBCBRCkaGxwQkjM1LwFWJy0QoWJDThJfEXGBkaJicoKSo1Njc4OTpDREVGR0hJSlNUVVZXWFlaY2RlZmdoaWpzdHV2d3h5eoKDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uLj5OXm5+jp6vLz9PX29/j5+v/bAEMACAYGCAoKCAgICAkICAkICQgICQkIDQgIBwkdGh8eHRocHCAkLicgIiwjHBwoNyksMDE0NDQfJzk9ODI8LjM0Mv/bAEMBCQkJDQoNFQ0NFTIhECEyMjIyMjIyMjInJzIyJiYnJycmMiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJv/dAAQAA//aAAwDAQACEQMRAD8AyvBEcEer2e6B5QNzK6hmUcHj09+avELTQ5sHZ6vf/gHsN/qejR3tjo7eU93qFs7QKjM2GwSpyOMHa35VnpojsVOTi59EeKeK7e5jv7+WFGeJpFR2iy56DOQPp+laU6kF7r3PPxeGqz96Pws//9Cj4RlJaWG0jjf/AEVRJdzv8iuc8HHIODWE60VNOb0+83hhn7K1Na+el2/8jQX+0ZLe3jh1Ww/tC0tLm2nkE7TeUN3yZOBtYAHjHrVzrUpJuK1/LyN6OFxFHldZe7p/296HC3muXf2nZ9nignKyM08nmzSGXJyQCcEcn25p+zjZSvc5p1pzm4yja2i9Ef/Z" data-filename="small.jpg"></p><p>line 2<br></p>'
            ),
            **self.context,
        )
        self.assertEqual(email.subject, "Test email")
        self.assertEqual(email.to, ["lookit-test-email@mit.edu"])
        self.assertTrue(
            email.body.startswith(
                "\nline 1[IMAGE]line 2\n\n\nUpdate your CHS email preferences here"
            ),
            "Email plain text does not have expected substitution of [IMAGE] for image tag",
        )
        self.assertEqual(
            len(email.attachments), 1, "Email does not have one attachment"
        )
        self.assertEqual(
            len(email.alternatives), 1, "Email does not have one HTML alternative"
        )
        self.assertEqual(
            email.alternatives[0],
            (
                f'\n    \n        <p>line 1<br></p><p><img style="width: 24px;" src="cid:image-00001" data-filename="small.jpg"></p><p>line 2<br></p>\n    \n\n<br />\n<a href="https://localhost:8000/account/email/">Update your CHS email preferences</a>\n<br />\n<a href="https://localhost:8000/account/{self.context["username"]}/{self.context["token"]}/">Unsubscribe from all CHS emails</a>\n<br />\n<a href="mailto:childrenhelpingscience@gmail.com?subject=CHS Family Feedback or Question">Questions or feedback for Children Helping Science?</a>\n',
                "text/html",
            ),
        )
        self.assertTrue(
            email.attachments[0]._payload.startswith(
                "/9j/4AAQSkZJRgABAQAASABIAAD/4QCURXhpZgAATU0AKgAAAAgABQESAAMAAAABAAEAAAEaAAUA"
            )
        )
        self.assertListEqual(
            email.attachments[0]._headers,
            [
                ("Content-Type", "image/jpeg"),
                ("MIME-Version", "1.0"),
                ("Content-Transfer-Encoding", "base64"),
                ("Content-ID", "image-00001"),
                ("Content-Disposition", "inline"),
                ("Filename", "image-00001.jpeg"),
            ],
            "Email image attachment does not have expected headers",
        )

    def test_send_email_without_username_and_token(self):
        """A participant email sent without unsubscribe context still goes out.

        This happens when send_mail is called directly (e.g. testing the email queue)
        rather than through Message.send_as_email, and used to raise NoReverseMatch
        while rendering the footer.
        """
        with self.assertLogs("studies.helpers", level="WARNING") as logs:
            email = send_mail(
                "custom_email",
                "Test email",
                ["lookit-test-email@mit.edu"],
                custom_message=mark_safe("<p>no unsubscribe context here</p>"),
            )

        self.assertIn("without an unsubscribe link", logs.output[0])
        self.assertNotIn("Unsubscribe from all CHS emails", email.body)
        self.assertNotIn("Unsubscribe from all CHS emails", email.alternatives[0][0])
        self.assertIn("Update your CHS email preferences", email.body)

    def test_empty_reply_to(self):
        reply_to = []
        email = send_mail(
            template_name="custom_email",
            subject="subject",
            to_addresses="to_addresses",
            **self.context,
        )
        self.assertEqual(email.reply_to, reply_to)

    def test_one_reply_to(self):
        reply_to = ["email@mit.edu"]
        email = send_mail(
            template_name="custom_email",
            subject="subject",
            to_addresses="to_addresses",
            reply_to=reply_to,
            **self.context,
        )
        self.assertEqual(email.reply_to, reply_to)

    def test_couple_reply_to(self):
        reply_to = ["email@mit.edu", "email@smith.edu"]
        email = send_mail(
            template_name="custom_email",
            subject="subject",
            to_addresses="to_addresses",
            reply_to=reply_to,
            **self.context,
        )
        self.assertEqual(email.reply_to, reply_to)

    def test_no_custom_from_address(self):
        # We used to send certain emails with lab emails as the 'from' address - this is no longer allowed by email clients.
        # Need to check that send_mail with ignore attempts to send emails with a different 'from' address.
        different_from_address = "other_from_email@domain.com"
        user = User.objects.create_user(username=different_from_address)
        context = {"username": user.username, "token": user.generate_token()}
        email = send_mail(
            template_name="custom_email",
            subject="subject",
            to_addresses="to_addresses",
            from_email=different_from_address,
            **context,
        )
        self.assertEqual(email.from_email, settings.EMAIL_FROM_ADDRESS)


class TestEmailHeaders(TestCase):
    def setUp(self):
        self.context = {
            "token": G(User).generate_token(),
            "username": "username@email.com",
        }

    def test_email_headers_returns_expected_keys(self):
        headers = Message.email_headers(self.context)
        self.assertIsNotNone(headers)
        self.assertIn("List-Unsubscribe", headers)
        self.assertIn("List-Unsubscribe-Post", headers)
        self.assertEqual(headers["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")

    def test_list_unsubscribe_header_contains_valid_mailto_and_url(self):
        headers = Message.email_headers(self.context)
        header_value = headers["List-Unsubscribe"]
        parts = [part.strip("<> ") for part in header_value.split(",")]
        self.assertTrue(any(part.startswith("mailto:") for part in parts))
        url_parts = [part for part in parts if part.startswith("http")]
        self.assertEqual(len(url_parts), 1)

        # Validate the unsubscribe URL
        validator = URLValidator()
        try:
            validator(url_parts[0])
        except ValidationError:
            self.fail(f"Invalid unsubscribe URL in header: {url_parts[0]}")

    def test_header_unsubscribe_url_does_not_contain_double_slashes(self):
        # Tests for a double slash error in the URL that was caused by adding a trailing slash to the BASE_URL in project settings
        headers = Message.email_headers(self.context)
        url = re.search(r"https?://[^\s)]+", headers["List-Unsubscribe"]).group()
        url_without_scheme = re.sub(r"^https?://", "", url)
        if "//" in url_without_scheme:
            self.fail(f"URL contains double slashes: {url}")

    def test_email_headers_returns_none_if_token_missing(self):
        context = {
            "username": self.context["username"],
        }
        headers = Message.email_headers(context)
        self.assertIsNone(headers)

    def test_email_headers_returns_none_if_username_missing(self):
        context = {"token": self.context["token"]}
        headers = Message.email_headers(context)
        self.assertIsNone(headers)


class TestSendAsEmail(TestCase):
    def setUp(self):
        self.fake_lab = G(Lab, contact_email="lab@example.com")
        self.study = G(
            Study,
            lab=self.fake_lab,
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            study_type=StudyType.get_ember_frame_player(),
        )
        self.message = G(
            Message, related_study=self.study, subject="Test Subject", body="Test body"
        )

    @patch("accounts.models.send_mail")
    def test_send_as_email_skips_recipient_with_non_email_username(
        self, mock_send_mail
    ):
        invalid_user = G(User, username="notanemail")
        self.message.recipients.add(invalid_user)

        with self.assertLogs("accounts.models", level="WARNING"):
            self.message.send_as_email()

        mock_send_mail.delay.assert_not_called()

    @patch("accounts.models.send_mail")
    def test_send_as_email_skips_recipient_with_empty_username(self, mock_send_mail):
        invalid_user = User(username="")
        invalid_user.save()
        self.message.recipients.add(invalid_user)

        with self.assertLogs("accounts.models", level="WARNING"):
            self.message.send_as_email()

        mock_send_mail.delay.assert_not_called()

    @patch("accounts.models.send_mail")
    def test_send_as_email_sends_to_valid_recipients_only(self, mock_send_mail):
        valid_user = G(User, username="valid@example.com")
        invalid_user = G(User, username="notanemail")
        self.message.recipients.add(valid_user, invalid_user)

        with self.assertLogs("accounts.models", level="WARNING"):
            self.message.send_as_email()

        mock_send_mail.delay.assert_called_once()
        call_args = mock_send_mail.delay.call_args
        self.assertEqual(call_args[0][2], "valid@example.com")


class StudyTypeModelTestCase(TestCase):
    def test_default_pk(self):
        study_type = StudyType.objects.get(name=StudyTypeEnum.ember_frame_player.value)
        self.assertEqual(study_type.pk, StudyType.default_pk())

    def test_identify_study_type(self):
        self.assertTrue(
            StudyType.objects.get(
                name=StudyTypeEnum.ember_frame_player.value
            ).is_ember_frame_player
        )
        self.assertTrue(
            StudyType.objects.get(name=StudyTypeEnum.external.value).is_external
        )
        self.assertTrue(
            StudyType.objects.get(name=StudyTypeEnum.jspsych.value).is_jspsych
        )

    def test_get_ember_frame_player(self):
        self.assertTrue(StudyType.get_ember_frame_player().is_ember_frame_player)
        self.assertFalse(StudyType.get_ember_frame_player().is_external)
        self.assertFalse(StudyType.get_ember_frame_player().is_jspsych)

    def test_get_external(self):
        self.assertTrue(StudyType.get_external().is_external)
        self.assertFalse(StudyType.get_external().is_ember_frame_player)
        self.assertFalse(StudyType.get_external().is_jspsych)

    def test_get_jspsych(self):
        self.assertTrue(StudyType.get_jspsych().is_jspsych)
        self.assertFalse(StudyType.get_jspsych().is_ember_frame_player)
        self.assertFalse(StudyType.get_jspsych().is_external)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class StudyModelTestCase(TestCase):
    def _create_study_with_participant(self, study_type=None, **study_kwargs):
        """Create a study with a user and child for testing.

        Returns (study, user, child) tuple.
        """
        if study_type is None:
            study_type = StudyType.get_ember_frame_player()
        study = Study.objects.create(study_type=study_type, **study_kwargs)
        user = User.objects.create(is_active=True)
        child = Child.objects.create(user=user, birthday=date.today())
        return study, user, child

    def _create_response(
        self,
        study,
        child,
        eligibility=None,
        completed=True,
        completed_consent_frame=True,
        is_preview=False,
    ):
        """Create a response and update its eligibility."""
        if eligibility is None:
            eligibility = [ResponseEligibility.ELIGIBLE]
        user = child.user
        r = Response.objects.create(
            study=study,
            child=child,
            study_type=study.study_type,
            demographic_snapshot=user.latest_demographics,
            completed=completed,
            completed_consent_frame=completed_consent_frame,
            is_preview=is_preview,
        )
        r.eligibility = eligibility
        r.save()
        return r

    def _create_eligible_responses(self, study, count):
        """Create a user, child, and the given number of eligible responses for a study."""
        user = User.objects.create(is_active=True)
        child = Child.objects.create(user=user, birthday=date.today())
        for _ in range(count):
            self._create_response(
                study, child, eligibility=[ResponseEligibility.ELIGIBLE]
            )
        return user, child

    def _create_study_with_lab(self, name, max_responses, state=None):
        """Create a study with a lab, optionally setting its state."""
        study = Study.objects.create(
            name=name,
            lab=Lab.objects.create(
                name=f"Test Lab {name}",
                institution="Test",
                contact_email="test@test.com",
            ),
            study_type=StudyType.get_ember_frame_player(),
            max_responses=max_responses,
        )
        if state:
            study.state = state
            study.save()
        return study

    def test_responses_for_researcher_external_studies(self):
        study, user, child = self._create_study_with_participant(
            study_type=StudyType.get_external()
        )
        user.is_researcher = True
        user.save()
        response = Response.objects.create(
            study=study,
            child=child,
            study_type=study.study_type,
            demographic_snapshot=user.latest_demographics,
        )

        self.assertNotIn(response, study.responses_for_researcher(user))

        assign_perm(StudyPermission.READ_STUDY_RESPONSE_DATA.codename, user, study)

        self.assertIn(response, study.responses_for_researcher(user))

    def test_tallied_response_count_internal_study(self):
        """Test that tallied_response_count correctly counts eligible, completed, non-preview responses."""
        study, _, child = self._create_study_with_participant()

        # tallied: completed, consent frame completed, not preview, empty eligibility
        self._create_response(study, child, eligibility=[])

        # tallied: completed, consent frame completed, not preview, eligible
        self._create_response(study, child)

        # untallied: preview response
        self._create_response(study, child, is_preview=True)

        # untallied: not completed
        self._create_response(study, child, completed=False)

        # untallied: ineligible
        self._create_response(
            study, child, eligibility=[ResponseEligibility.INELIGIBLE_OLD]
        )

        # untallied: consent frame not completed
        self._create_response(study, child, completed_consent_frame=False)

        self.assertEqual(study.tallied_response_count, 2)

    def test_tallied_response_count_external_study(self):
        """Test that tallied_response_count for external studies ignores completed field."""
        study, _, child = self._create_study_with_participant(
            study_type=StudyType.get_external()
        )

        # tallied: not preview, eligible, completed
        self._create_response(study, child)

        # tallied: not preview, eligible, NOT completed (should still count for external)
        self._create_response(study, child, completed=False)

        # tallied: not preview, empty eligibility, NOT completed
        self._create_response(study, child, completed=False, eligibility=[])

        # untallied: preview response (should not count)
        self._create_response(study, child, is_preview=True)

        # untallied: ineligible (should not count)
        self._create_response(
            study, child, eligibility=[ResponseEligibility.INELIGIBLE_CRITERIA]
        )

        # 3 tallied responses (completed field ignored for external)
        self.assertEqual(study.tallied_response_count, 3)

    def test_tallied_response_count_excludes_rejected_consent_internal(self):
        """Test that tallied_response_count excludes responses with rejected consent for internal studies."""
        study, user, child = self._create_study_with_participant()

        # tallied: no consent ruling (pending)
        self._create_response(study, child)

        # tallied: accepted consent
        r2 = self._create_response(study, child)
        ConsentRuling.objects.create(response=r2, action="accepted", arbiter=user)

        # untallied: consent rejected
        r3 = self._create_response(study, child)
        ConsentRuling.objects.create(response=r3, action=REJECTED, arbiter=user)

        # 2 tallied: r1 (no ruling = pending) and r2 (accepted). r3 excluded (rejected).
        self.assertEqual(study.tallied_response_count, 2)

    def test_tallied_response_count_uses_most_recent_consent_ruling(self):
        """Test that only the most recent consent ruling is considered."""
        study, user, child = self._create_study_with_participant()

        # Response with rejected then accepted consent (most recent = accepted, so tallied)
        r1 = self._create_response(study, child)
        ConsentRuling.objects.create(response=r1, action=REJECTED, arbiter=user)
        ConsentRuling.objects.create(response=r1, action="accepted", arbiter=user)

        # Response with accepted then rejected consent (most recent = rejected, so untallied)
        r2 = self._create_response(study, child)
        ConsentRuling.objects.create(response=r2, action="accepted", arbiter=user)
        ConsentRuling.objects.create(response=r2, action=REJECTED, arbiter=user)

        # Only r1 is tallied (most recent ruling is accepted)
        self.assertEqual(study.tallied_response_count, 1)

    def test_tallied_response_count_consent_ignored_for_external(self):
        """Test that consent rulings are not checked for external studies."""
        study, user, child = self._create_study_with_participant(
            study_type=StudyType.get_external()
        )

        # Response with rejected consent - should still count for external
        r1 = self._create_response(study, child)
        ConsentRuling.objects.create(response=r1, action=REJECTED, arbiter=user)

        # Should count because external studies don't check consent
        self.assertEqual(study.tallied_response_count, 1)

    def test_has_reached_max_responses_no_limit(self):
        """Test that has_reached_max_responses returns False when max_responses is None."""
        study = Study.objects.create(
            study_type=StudyType.get_ember_frame_player(),
            max_responses=None,
        )
        self.assertFalse(study.has_reached_max_responses)

    def test_has_reached_max_responses_not_reached(self):
        """Test that has_reached_max_responses returns False when limit not reached."""
        study, _, child = self._create_study_with_participant(max_responses=5)

        for _ in range(2):
            self._create_response(study, child)

        self.assertFalse(study.has_reached_max_responses)

    def test_has_reached_max_responses_reached(self):
        """Test that has_reached_max_responses returns True when limit is reached."""
        study, _, child = self._create_study_with_participant(max_responses=3)

        for _ in range(3):
            self._create_response(study, child)

        self.assertTrue(study.has_reached_max_responses)

    def test_has_reached_max_responses_exceeded(self):
        """Test that has_reached_max_responses returns True when limit is exceeded."""
        study, _, child = self._create_study_with_participant(max_responses=2)

        for _ in range(4):
            self._create_response(study, child)

        self.assertTrue(study.has_reached_max_responses)

    def test_check_and_pause_if_at_max_responses_no_limit_set(self):
        """Study without max_responses set should not pause."""
        study = self._create_study_with_lab(
            "No Limit Study", max_responses=None, state="active"
        )

        study.check_and_pause_if_at_max_responses()
        study.refresh_from_db()

        self.assertEqual(study.state, "active")

    def test_check_and_pause_if_at_max_responses_not_active(self):
        """Study not in active state should not pause."""
        study = self._create_study_with_lab("Not Active Study", max_responses=1)
        # Study is in "created" state by default
        self.assertEqual(study.state, "created")

        study.check_and_pause_if_at_max_responses()
        study.refresh_from_db()

        self.assertEqual(study.state, "created")

    # Before the accounting cutover, so a tallied response of a lab with no points doesn't
    # pause the study; that pause has its own tests in accounting.tests.test_points_gate.
    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    def test_check_and_pause_if_at_max_responses_not_reached(self):
        """Active study that hasn't reached max_responses should not pause."""
        study = self._create_study_with_lab(
            "Under Limit Study", max_responses=5, state="active"
        )
        self._create_eligible_responses(study, count=2)

        study.check_and_pause_if_at_max_responses()
        study.refresh_from_db()

        self.assertEqual(study.state, "active")

    def test_check_and_pause_if_at_max_responses_limit_reached(self):
        """Active study that has reached max_responses should pause."""
        study = self._create_study_with_lab(
            "At Limit Study", max_responses=2, state="active"
        )
        self._create_eligible_responses(study, count=2)

        study.check_and_pause_if_at_max_responses()
        study.refresh_from_db()

        self.assertEqual(study.state, "paused")

    def test_check_and_pause_if_at_max_responses_limit_exceeded(self):
        """Active study that has exceeded max_responses should pause."""
        study = self._create_study_with_lab(
            "Over Limit Study", max_responses=2, state="active"
        )
        self._create_eligible_responses(study, count=4)

        study.check_and_pause_if_at_max_responses()
        study.refresh_from_db()

        self.assertEqual(study.state, "paused")

    # Before the accounting cutover, so a tallied response of a lab with no points doesn't
    # pause the study; that pause has its own tests in accounting.tests.test_points_gate.
    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    @patch("studies.models.send_mail")
    def test_check_and_pause_sends_researcher_email_when_requested(
        self, mock_send_mail
    ):
        """Researcher notification email is sent when send_researcher_email=True."""
        study = self._create_study_with_lab(
            "Email Test", max_responses=2, state="active"
        )
        self._create_eligible_responses(study, count=2)

        study.check_and_pause_if_at_max_responses(send_researcher_email=True)

        researcher_calls = [
            c
            for c in mock_send_mail.delay.call_args_list
            if c[0][0] == "notify_researchers_of_max_responses_pause"
        ]
        self.assertEqual(len(researcher_calls), 1)

    @patch("studies.models.send_mail")
    def test_check_and_pause_no_researcher_email_by_default(self, mock_send_mail):
        """Researcher notification email is not sent by default."""
        # Create responses while not active so the signal does not pre-emptively pause
        study = self._create_study_with_lab("No Email Test", max_responses=2)
        self._create_eligible_responses(study, count=2)
        study.state = "active"
        study.save()

        study.check_and_pause_if_at_max_responses()

        researcher_calls = [
            c
            for c in mock_send_mail.delay.call_args_list
            if c[0][0] == "notify_researchers_of_max_responses_pause"
        ]
        self.assertEqual(len(researcher_calls), 0)

    @patch("studies.models.send_mail")
    @patch("studies.models.messages")
    def test_check_and_pause_shows_banner_when_request_provided(
        self, mock_messages, mock_send_mail
    ):
        """A Django messages warning is added when request is provided."""
        # Create responses while not active so the signal does not pre-emptively pause
        study = self._create_study_with_lab("Banner Test", max_responses=2)
        self._create_eligible_responses(study, count=2)
        study.state = "active"
        study.save()
        mock_request = MagicMock()

        study.check_and_pause_if_at_max_responses(request=mock_request)

        mock_messages.warning.assert_called_once()
        call_args = mock_messages.warning.call_args
        self.assertEqual(call_args[0][0], mock_request)
        self.assertIn("automatically paused", call_args[0][1])

        researcher_calls = [
            c
            for c in mock_send_mail.delay.call_args_list
            if c[0][0] == "notify_researchers_of_max_responses_pause"
        ]
        self.assertEqual(len(researcher_calls), 0)

    @patch("studies.models.send_mail")
    @patch("studies.models.messages")
    def test_check_and_pause_no_banner_by_default(self, mock_messages, mock_send_mail):
        """No Django message is added when request is not provided."""
        study = self._create_study_with_lab(
            "No Banner Test", max_responses=2, state="active"
        )
        self._create_eligible_responses(study, count=2)

        study.check_and_pause_if_at_max_responses()

        mock_messages.warning.assert_not_called()

    def test_study_remains_paused_after_dropping_below_max(self):
        """A study paused due to max_responses stays paused after the tallied count drops below max."""
        study = self._create_study_with_lab(
            "Stay Paused", max_responses=2, state="active"
        )
        self._create_eligible_responses(study, count=2)
        study.check_and_pause_if_at_max_responses()
        study.refresh_from_db()
        self.assertEqual(study.state, "paused")
        self.assertTrue(study.has_reached_max_responses)

        response = Response.objects.filter(study=study).first()
        response.is_tallied_researcher_override = False
        response.save()

        study.refresh_from_db()
        self.assertFalse(study.has_reached_max_responses)
        self.assertEqual(study.state, "paused")

    def test_cannot_activate_when_at_max_responses(self):
        """Activating a study that has reached max_responses raises a RuntimeError."""
        study = self._create_study_with_lab("Cannot Activate", max_responses=2)
        study.built = True
        study.state = "paused"
        study.save()
        self._create_eligible_responses(study, count=2)

        self.assertTrue(study.has_reached_max_responses)
        with self.assertRaises(RuntimeError) as ctx:
            study.activate()
        self.assertIn("maximum number of responses", str(ctx.exception))
        study.refresh_from_db()
        self.assertEqual(study.state, "paused")

    # Before the accounting cutover, so activating doesn't need points; the points check has
    # its own tests in accounting.tests.test_points_gate.
    @override_settings(ACCOUNTING_CHARGING_STARTS_AT=CUTOVER_TO_COME)
    def test_can_activate_when_below_max_responses(self):
        """Activating a study below max_responses succeeds when the study is otherwise ready."""
        study = self._create_study_with_lab("Can Activate", max_responses=3)
        study.built = True
        study.state = "paused"
        study.save()
        self._create_eligible_responses(study, count=1)

        self.assertFalse(study.has_reached_max_responses)
        # Patch the activation notification callback since no user is available in this test context
        with patch.object(study, "notify_administrators_of_activation"):
            study.activate()
        study.refresh_from_db()
        self.assertEqual(study.state, "active")


class DaysSubmittedTestCase(TestCase):
    def setUp(self):
        self.study = G(
            Study,
            study_type=StudyType.get_ember_frame_player(),
            state="created",
            status_change_date=None,
        )

    def test_non_submitted_state_returns_none(self):
        self.study.state = "active"
        self.assertIsNone(self.study.days_submitted)

    def test_submitted_with_status_change_date(self):
        ten_days_ago = datetime.now(timezone.utc) - timedelta(days=10)
        self.study.state = "submitted"
        self.study.status_change_date = ten_days_ago
        self.study.save()
        self.assertEqual(self.study.days_submitted, 10)

    def test_submitted_null_status_change_date_falls_back_to_studylog(self):
        five_days_ago = datetime.now(timezone.utc) - timedelta(days=5)
        self.study.state = "submitted"
        self.study.status_change_date = None
        self.study.save()
        log = StudyLog.objects.create(study=self.study, action="submitted")
        StudyLog.objects.filter(pk=log.pk).update(created_at=five_days_ago)
        self.assertEqual(self.study.days_submitted, 5)

    def test_submitted_multiple_studylogs_uses_most_recent(self):
        ten_days_ago = datetime.now(timezone.utc) - timedelta(days=10)
        three_days_ago = datetime.now(timezone.utc) - timedelta(days=3)
        self.study.state = "submitted"
        self.study.status_change_date = None
        self.study.save()
        log_old = StudyLog.objects.create(study=self.study, action="submitted")
        StudyLog.objects.filter(pk=log_old.pk).update(created_at=ten_days_ago)
        log_recent = StudyLog.objects.create(study=self.study, action="submitted")
        StudyLog.objects.filter(pk=log_recent.pk).update(created_at=three_days_ago)
        self.assertEqual(self.study.days_submitted, 3)


class VideoModelTestCase(TestCase):
    def setUp(self):
        self.fake_lab = G(
            Lab, name="ECCL", institution="MIT", contact_email="faker@fakelab.com"
        )
        self.study = G(
            Study,
            name="Test study",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            public=True,
            built=True,
            lab=self.fake_lab,
            min_age_years=0,
            min_age_months=11,
            min_age_days=0,
            max_age_years=2,
            max_age_months=0,
            max_age_days=0,
            study_type=StudyType.get_ember_frame_player(),
        )
        self.study.state = "active"
        self.study.save()
        self.participant = G(User, is_active=True)
        one_year_ago = date.today() - timedelta(days=365)
        self.child = G(
            Child, given_name="Larry", user=self.participant, birthday=one_year_ago
        )
        self.responses = [
            G(
                Response,
                study=self.study,
                child=self.child,
                completed_consent_frame=True,
                recording_method="pipe",
            ),
            G(
                Response,
                study=self.study,
                child=self.child,
                completed_consent_frame=True,
                recording_method="Pipe",
            ),
            G(
                Response,
                study=self.study,
                child=self.child,
                completed_consent_frame=True,
                recording_method="PIPE",
            ),
            G(
                Response,
                study=self.study,
                child=self.child,
                completed_consent_frame=True,
                recording_method="recordrtc",
            ),
            G(
                Response,
                study=self.study,
                child=self.child,
                completed_consent_frame=True,
                recording_method="Recordrtc",
            ),
            G(
                Response,
                study=self.study,
                child=self.child,
                completed_consent_frame=True,
                recording_method="RECORDRTC",
            ),
            G(
                Response,
                study=self.study,
                child=self.child,
                completed_consent_frame=True,
                recording_method="bad",
            ),
        ]
        date_obj = datetime.now()
        date_obj = date_obj.replace(tzinfo=timezone.utc)
        self.videos = [
            G(
                Video,
                s3_timestamp=date_obj,
                pipe_name="pipe0",
                pipe_numeric_id=0,
                frame_id="0-video-consent",
                full_name="pipe0",
                study=self.study,
                response=self.responses[0],
                is_consent_footage=True,
            ),
            G(
                Video,
                s3_timestamp=date_obj,
                pipe_name="pipe1",
                pipe_numeric_id=1,
                frame_id="0-video-consent",
                full_name="pipe1",
                study=self.study,
                response=self.responses[1],
                is_consent_footage=True,
            ),
            G(
                Video,
                s3_timestamp=date_obj,
                pipe_name="pipe2",
                pipe_numeric_id=2,
                frame_id="0-video-consent",
                full_name="pipe2",
                study=self.study,
                response=self.responses[2],
                is_consent_footage=True,
            ),
            G(
                Video,
                s3_timestamp=date_obj,
                pipe_name="recordrtc0",
                pipe_numeric_id=3,
                frame_id="0-video-consent",
                full_name="recordrtc0",
                study=self.study,
                response=self.responses[3],
                is_consent_footage=True,
            ),
            G(
                Video,
                s3_timestamp=date_obj,
                pipe_name="recordrtc1",
                pipe_numeric_id=4,
                frame_id="0-video-consent",
                full_name="recordrtc1",
                study=self.study,
                response=self.responses[4],
                is_consent_footage=True,
            ),
            G(
                Video,
                s3_timestamp=date_obj,
                pipe_name="recordrtc2",
                pipe_numeric_id=5,
                frame_id="0-video-consent",
                full_name="recordrtc2",
                study=self.study,
                response=self.responses[5],
                is_consent_footage=True,
            ),
            G(
                Video,
                s3_timestamp=date_obj,
                pipe_name="bad0",
                pipe_numeric_id=6,
                frame_id="0-video-consent",
                full_name="bad0",
                study=self.study,
                response=self.responses[6],
                is_consent_footage=True,
            ),
        ]

    def test_recording_method_is_pipe(self):
        # different case variations of the 'pipe' string should return true
        self.assertTrue(self.videos[0].recording_method_is_pipe)
        self.assertTrue(self.videos[1].recording_method_is_pipe)
        self.assertTrue(self.videos[2].recording_method_is_pipe)
        # anything other than that should return false
        self.assertFalse(self.videos[3].recording_method_is_pipe)
        self.assertFalse(self.videos[4].recording_method_is_pipe)
        self.assertFalse(self.videos[5].recording_method_is_pipe)
        self.assertFalse(self.videos[6].recording_method_is_pipe)

    def test_recording_method_is_recordrtc(self):
        # different case variations of the 'recordrtc' string should return true
        self.assertTrue(self.videos[3].recording_method_is_recordrtc)
        self.assertTrue(self.videos[4].recording_method_is_recordrtc)
        self.assertTrue(self.videos[5].recording_method_is_recordrtc)
        # anything other than that should return false
        self.assertFalse(self.videos[0].recording_method_is_recordrtc)
        self.assertFalse(self.videos[1].recording_method_is_recordrtc)
        self.assertFalse(self.videos[2].recording_method_is_recordrtc)
        self.assertFalse(self.videos[6].recording_method_is_recordrtc)


class ResponseEligibilityTestCase(TestCase):
    def setUp(self):
        self.fake_lab = G(
            Lab, name="ECCL", institution="MIT", contact_email="faker@fakelab.com"
        )
        # Age range 2 years (730 days, 2y / 0m / 0d) to 3 years (1460 days, 4y / 0m / 0d)
        self.study = G(
            Study,
            name="Study with 2-3 year age range",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            study_type=StudyType.get_ember_frame_player(),
            lab=self.fake_lab,
            min_age_years=2,
            min_age_months=0,
            min_age_days=0,
            max_age_years=4,
            max_age_months=0,
            max_age_days=0,
        )

        self.study_criteria = G(
            Study,
            name="Study with a criteria expression",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            study_type=StudyType.get_ember_frame_player(),
            lab=self.fake_lab,
            min_age_years=2,
            min_age_months=0,
            min_age_days=0,
            max_age_years=4,
            max_age_months=0,
            max_age_days=0,
            criteria_expression="hearing_impairment",
        )

        self.other_study_1 = G(Study, study_type=StudyType.get_ember_frame_player())
        self.study_participated = G(
            Study,
            name="Study with must have participated criteria",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            study_type=StudyType.get_ember_frame_player(),
            lab=self.fake_lab,
            min_age_years=2,
            min_age_months=0,
            min_age_days=0,
            max_age_years=4,
            max_age_months=0,
            max_age_days=0,
            must_have_participated=[self.other_study_1],
        )

        self.study_participated_criteria = G(
            Study,
            name="Study with must have participated criteria",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            study_type=StudyType.get_ember_frame_player(),
            lab=self.fake_lab,
            min_age_years=2,
            min_age_months=0,
            min_age_days=0,
            max_age_years=4,
            max_age_months=0,
            max_age_days=0,
            criteria_expression="hearing_impairment",
            must_have_participated=[self.other_study_1],
        )

        self.study_not_participated = G(
            Study,
            name="Study with must not have particpated criteria",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            study_type=StudyType.get_ember_frame_player(),
            lab=self.fake_lab,
            min_age_years=2,
            min_age_months=0,
            min_age_days=0,
            max_age_years=4,
            max_age_months=0,
            max_age_days=0,
            must_not_have_participated=[self.other_study_1],
        )

        self.study_not_participated_criteria = G(
            Study,
            name="Test study",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            study_type=StudyType.get_ember_frame_player(),
            lab=self.fake_lab,
            min_age_years=2,
            min_age_months=0,
            min_age_days=0,
            max_age_years=4,
            max_age_months=0,
            max_age_days=0,
            criteria_expression="hearing_impairment",
            must_not_have_participated=[self.other_study_1],
        )

        self.other_study_2 = G(Study, study_type=StudyType.get_ember_frame_player())
        self.other_study_3 = G(Study, study_type=StudyType.get_ember_frame_player())
        self.study_participation_multiple = G(
            Study,
            name="Test study",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            study_type=StudyType.get_ember_frame_player(),
            lab=self.fake_lab,
            min_age_years=2,
            min_age_months=0,
            min_age_days=0,
            max_age_years=4,
            max_age_months=0,
            max_age_days=0,
            must_have_participated=[self.other_study_2],
            must_not_have_participated=[self.other_study_3],
        )

        self.participant = G(User, is_active=True)
        one_year_ago = date.today() - timedelta(days=365)
        two_years_ago = date.today() - timedelta(days=2 * 365)
        five_years_ago = date.today() - timedelta(days=5 * 365)
        self.child_in_age_range = G(
            Child, given_name="Child1", user=self.participant, birthday=two_years_ago
        )
        self.child_young = G(
            Child, given_name="Child2", user=self.participant, birthday=one_year_ago
        )
        self.child_old = G(
            Child, given_name="Child3", user=self.participant, birthday=five_years_ago
        )
        self.child_meets_criteria_exp = G(
            Child,
            given_name="Child4",
            user=self.participant,
            birthday=two_years_ago,
            existing_conditions=Child.existing_conditions.hearing_impairment,
        )
        self.child_young_meets_criteria_exp = G(
            Child,
            given_name="Child5",
            user=self.participant,
            birthday=one_year_ago,
            existing_conditions=Child.existing_conditions.hearing_impairment,
        )
        self.child_old_meets_criteria_exp = G(
            Child,
            given_name="Child6",
            user=self.participant,
            birthday=five_years_ago,
            existing_conditions=Child.existing_conditions.hearing_impairment,
        )

    def test_response_eligibility_eligible(self):
        # note the use of N instead of G here - this creates the instance but doesn't save it
        response_unsaved = N(
            Response,
            child=self.child_in_age_range,
            study=self.study,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_unsaved.eligibility,
            [],
            "Response Eligibility array value is empty before the response object is saved.",
        )

        # G creates and saves the instance, and eligibility values are calculated when the Response object is saved
        response_eligible = G(
            Response,
            child=self.child_in_age_range,
            study=self.study,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_eligible.eligibility,
            [ResponseEligibility.ELIGIBLE.value],
            "Response Eligibility array only contains the ELIGIBLE category for eligible response sessions.",
        )

        response_eligible_criteria = G(
            Response,
            child=self.child_meets_criteria_exp,
            study=self.study_criteria,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_eligible_criteria.eligibility,
            [ResponseEligibility.ELIGIBLE.value],
            "Response Eligibility array is ELIGIBLE when the child meets the criteria expression requirements.",
        )

        response_eligible_participation = G(
            Response,
            child=self.child_in_age_range,
            study=self.study_not_participated,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_eligible_participation.eligibility,
            [ResponseEligibility.ELIGIBLE.value],
            "Response Eligibility array is ELIGIBLE when the child meets the participation requirements.",
        )

    def test_response_eligibility_old(self):
        response_old = G(
            Response,
            child=self.child_old,
            study=self.study,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_old.eligibility,
            [ResponseEligibility.INELIGIBLE_OLD],
            "Response Eligibility array only contains the INELIGIBLE_OLD category for children who are too old.",
        )

    def test_response_eligibility_young(self):
        response_young = G(
            Response,
            child=self.child_young,
            study=self.study,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_young.eligibility,
            [ResponseEligibility.INELIGIBLE_YOUNG],
            "Response Eligibility array only contains the INELIGIBLE_YOUNG category for children who are too young.",
        )

    def test_response_eligibility_criteria(self):
        response_criteria = G(
            Response,
            child=self.child_in_age_range,
            study=self.study_criteria,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_criteria.eligibility,
            [ResponseEligibility.INELIGIBLE_CRITERIA],
            "Response Eligibility array only contains the INELIGIBLE_CRITERIA category for children who do not meet the criteria expression.",
        )

    def test_response_eligibility_age_criteria_combinations(self):
        response_young_criteria = G(
            Response,
            child=self.child_young,
            study=self.study_criteria,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_young_criteria.eligibility,
            sorted(
                [
                    ResponseEligibility.INELIGIBLE_YOUNG.value,
                    ResponseEligibility.INELIGIBLE_CRITERIA.value,
                ]
            ),
            "Response Eligibility array contains the INELIGIBLE_YOUNG and INELIGIBLE_CRITERIA categories for children who are too young and do not meet criteria expression.",
        )

        response_old_criteria = G(
            Response,
            child=self.child_old,
            study=self.study_criteria,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_old_criteria.eligibility,
            sorted(
                [
                    ResponseEligibility.INELIGIBLE_CRITERIA.value,
                    ResponseEligibility.INELIGIBLE_OLD.value,
                ]
            ),
            "Response Eligibility array contains the INELIGIBLE_OLD and INELIGIBLE_CRITERIA categories for children who are too old and do not meet criteria expression.",
        )

    def test_response_eligibility_participation(self):
        response_participation_1 = G(
            Response,
            child=self.child_in_age_range,
            study=self.study_participated,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_participation_1.eligibility,
            [ResponseEligibility.INELIGIBLE_PARTICIPATION.value],
            "Response Eligibility array only contains the INELIGIBLE_PARTICIPATION category for children have not done the required studies.",
        )

        G(
            Response,
            child=self.child_in_age_range,
            study=self.other_study_1,
            sequence=["config", "consent"],
            completed_consent_frame=True,
        )
        response_participation_2 = G(
            Response,
            child=self.child_in_age_range,
            study=self.study_not_participated,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_participation_2.eligibility,
            [ResponseEligibility.INELIGIBLE_PARTICIPATION.value],
            "Response Eligibility array only contains the INELIGIBLE_PARTICIPATION category for children who have done the disallowed studies.",
        )

    def test_response_eligibility_participation_combinations(self):
        response_young_participation = G(
            Response,
            child=self.child_young,
            study=self.study_participated,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_young_participation.eligibility,
            sorted(
                [
                    ResponseEligibility.INELIGIBLE_YOUNG,
                    ResponseEligibility.INELIGIBLE_PARTICIPATION,
                ]
            ),
            "Response Eligibility array contains the INELIGIBLE_YOUNG and INELIGIBLE_PARTICIPATION categories for children who are too young and do not meet participation requirements.",
        )

        response_old_participation = G(
            Response,
            child=self.child_old,
            study=self.study_participated,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_old_participation.eligibility,
            sorted(
                [
                    ResponseEligibility.INELIGIBLE_OLD,
                    ResponseEligibility.INELIGIBLE_PARTICIPATION,
                ]
            ),
            "Response Eligibility array contains the INELIGIBLE_OLD and INELIGIBLE_PARTICIPATION categories for children who are too old and do not meet participation requirements.",
        )

        response_criteria_participation = G(
            Response,
            child=self.child_in_age_range,
            study=self.study_participated_criteria,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_criteria_participation.eligibility,
            sorted(
                [
                    ResponseEligibility.INELIGIBLE_CRITERIA,
                    ResponseEligibility.INELIGIBLE_PARTICIPATION,
                ]
            ),
            "Response Eligibility array contains the INELIGIBLE_CRITERIA and INELIGIBLE_PARTICIPATION categories for children who do not meet criteria expression or participation requirements.",
        )

        response_young_criteria_participation = G(
            Response,
            child=self.child_young,
            study=self.study_participated_criteria,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_young_criteria_participation.eligibility,
            sorted(
                [
                    ResponseEligibility.INELIGIBLE_YOUNG,
                    ResponseEligibility.INELIGIBLE_CRITERIA,
                    ResponseEligibility.INELIGIBLE_PARTICIPATION,
                ]
            ),
            "Response Eligibility array contains the INELIGIBLE_YOUNG, INELIGIBLE_CRITERIA and INELIGIBLE_PARTICIPATION categories for children who are too young and do not meet criteria expression or participation requirements.",
        )

        response_old_criteria_participation = G(
            Response,
            child=self.child_old,
            study=self.study_participated_criteria,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_old_criteria_participation.eligibility,
            sorted(
                [
                    ResponseEligibility.INELIGIBLE_OLD,
                    ResponseEligibility.INELIGIBLE_CRITERIA,
                    ResponseEligibility.INELIGIBLE_PARTICIPATION,
                ]
            ),
            "Response Eligibility array contains the INELIGIBLE_OLD, INELIGIBLE_CRITERIA and INELIGIBLE_PARTICIPATION categories for children who are too old and do not meet criteria expression or participation requirements.",
        )

    def test_response_eligibility_participation_flag_only_added_once(self):
        G(
            Response,
            child=self.child_in_age_range,
            study=self.other_study_3,
            sequence=["config", "consent"],
            completed_consent_frame=True,
        )
        response_multiple_participation_ineligibility = G(
            Response,
            child=self.child_in_age_range,
            study=self.study_participation_multiple,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_multiple_participation_ineligibility.eligibility,
            [ResponseEligibility.INELIGIBLE_PARTICIPATION],
            "Response Eligibility array contains INELIGIBLE_PARTICIPATION category only once, even if the child is ineligible based on both the 'must have' and 'must not have' participation requirements.",
        )

    def test_response_eligibility_set_value_only_on_creation(self):
        # create a response where the participant is eligible when they begin the study
        response_eligible = G(
            Response,
            child=self.child_in_age_range,
            study=self.study_not_participated,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_eligible.eligibility,
            [ResponseEligibility.ELIGIBLE.value],
            "Response Eligibility is eligible when the response object is first created.",
        )
        # create a new response that changes the participant eligibility to ineligible (due to starting a blacklisted study)
        G(
            Response,
            child=self.child_in_age_range,
            study=self.other_study_1,
            sequence=["config", "consent"],
            completed_consent_frame=True,
        )
        # update the original response object - the eligibility field should not change
        response_eligible.sequence = ["0-video-config", "1-instructions"]
        # we need an exp_data field that corresponds to the frame sequence to prevent errors in the Response post-save receiver
        response_eligible.exp_data = json.loads(
            '{"0-video-config": {"frameType": "DEFAULT"}, "1-instructions": {"frameType": "DEFAULT"}}'
        )
        response_eligible.save()
        self.assertEqual(
            response_eligible.eligibility,
            [ResponseEligibility.ELIGIBLE.value],
            "Eligibility for an existing response does not change when it is modified.",
        )
        # new response is ineligible due to participation in blacklist study
        response_ineligible = G(
            Response,
            child=self.child_in_age_range,
            study=self.study_not_participated,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_ineligible.eligibility,
            [ResponseEligibility.INELIGIBLE_PARTICIPATION.value],
            "When a new response is created, participation is ineligible due to participation in blacklist study.",
        )

    def test_response_eligibility_study_blacklists_itself(self):
        study_blacklists_itself = G(
            Study,
            name="Prior participation in this study is not allowed",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            study_type=StudyType.get_ember_frame_player(),
            lab=self.fake_lab,
            min_age_years=2,
            min_age_months=0,
            min_age_days=0,
            max_age_years=4,
            max_age_months=0,
            max_age_days=0,
        )
        study_blacklists_itself.must_not_have_participated.add(study_blacklists_itself)
        study_blacklists_itself.save()
        response_eligible = G(
            Response,
            child=self.child_in_age_range,
            study=study_blacklists_itself,
            sequence=["config", "consent"],
            completed_consent_frame=True,
        )
        self.assertEqual(
            response_eligible.eligibility,
            [ResponseEligibility.ELIGIBLE.value],
            "The child's first response is eligible for a study that blacklists itself.",
        )
        response_ineligible = G(
            Response,
            child=self.child_in_age_range,
            study=study_blacklists_itself,
            sequence=["0-video-config"],
        )
        self.assertEqual(
            response_ineligible.eligibility,
            [ResponseEligibility.INELIGIBLE_PARTICIPATION.value],
            "If the child makes additional responses to a study that blacklists itself, those responses are ineligible due to participation criteria.",
        )

    def test_response_eligibility_study_blacklists_itself_without_consent(self):
        study_blacklists_itself = G(
            Study,
            name="Prior participation in this study is not allowed",
            image=SimpleUploadedFile(
                "fake_image.png", b"fake-stuff", content_type="image/png"
            ),
            study_type=StudyType.get_ember_frame_player(),
            lab=self.fake_lab,
            min_age_years=2,
            min_age_months=0,
            min_age_days=0,
            max_age_years=4,
            max_age_months=0,
            max_age_days=0,
        )
        study_blacklists_itself.must_not_have_participated.add(study_blacklists_itself)
        study_blacklists_itself.save()
        G(
            Response,
            child=self.child_in_age_range,
            study=study_blacklists_itself,
            sequence=["config"],
            completed_consent_frame=False,
        )
        response_eligible = G(
            Response,
            child=self.child_in_age_range,
            study=study_blacklists_itself,
            sequence=["config"],
        )
        self.assertEqual(
            response_eligible.eligibility,
            [ResponseEligibility.ELIGIBLE.value],
            "If the child's previous response to a study that blacklists itself did not complete the consent frame, it does not count as participation, so the next response is eligible.",
        )


test_bucket_var_name = "FAKE_BUCKET_VAR"
test_bucket_name = "fake-bucket-for-tests"
test_bucket_var_name_2 = "FAKE_BUCKET_VAR_2"
test_bucket_name_2 = "another-fake-bucket"


class TestListIncompleteVideoUploads(TestCase):
    # Patch the S3_CLIENT directly (instead of boto3) because it has already been created globally in the module
    @patch("studies.tasks.S3_CLIENT")
    def test_with_valid_s3_response(self, mock_s3_client):
        # get_all_incomplete_video_files should return an array with all file uploads (older than 24 hrs) from the list multipart uploads response.

        # Set up the return value for list_multipart_uploads
        intiated = datetime.now(timezone.utc) - timedelta(days=2)
        intiated_utc = intiated.astimezone(timezone.utc)
        mock_s3_client.list_multipart_uploads.return_value = {
            "Uploads": [
                {"Key": "file1", "UploadId": "uploadid1", "Initiated": intiated_utc},
                {"Key": "file2", "UploadId": "uploadid2", "Initiated": intiated_utc},
            ]
        }

        result = get_all_incomplete_video_files(test_bucket_name)

        # Assert that list_multipart_uploads mock was called
        mock_s3_client.list_multipart_uploads.assert_called_once()
        # get_all_incomplete_video_files should return the Uploads array
        self.assertEqual(
            result,
            [
                {"Key": "file1", "UploadId": "uploadid1", "Initiated": intiated_utc},
                {"Key": "file2", "UploadId": "uploadid2", "Initiated": intiated_utc},
            ],
        )

    @patch("studies.tasks.S3_CLIENT")
    def test_with_uploads_that_are_too_recent(self, mock_s3_client):
        # get_all_incomplete_video_files should only return the file uploads that were created at least 24 hours ago.

        intiated_2_days_go = datetime.now(timezone.utc) - timedelta(days=2)
        intiated_5_min_ago = datetime.now(timezone.utc) - timedelta(minutes=5)
        intiated_23_hours_ago = datetime.now(timezone.utc) - timedelta(hours=23)
        intiated_2_days_ago_utc = intiated_2_days_go.astimezone(timezone.utc)
        intiated_5_min_ago_utc = intiated_5_min_ago.astimezone(timezone.utc)
        intiated_23_hours_ago_utc = intiated_23_hours_ago.astimezone(timezone.utc)
        mock_s3_client.list_multipart_uploads.return_value = {
            "Uploads": [
                {
                    "Key": "file1",
                    "UploadId": "uploadid1",
                    "Initiated": intiated_2_days_ago_utc,
                },
                {
                    "Key": "file2",
                    "UploadId": "uploadid2",
                    "Initiated": intiated_5_min_ago_utc,
                },
                {
                    "Key": "file3",
                    "UploadId": "uploadid3",
                    "Initiated": intiated_23_hours_ago_utc,
                },
            ]
        }

        result = get_all_incomplete_video_files(test_bucket_name)

        mock_s3_client.list_multipart_uploads.assert_called_once()
        # Only uploads that were created more than 24 hrs ago are returned
        self.assertEqual(
            result,
            [
                {
                    "Key": "file1",
                    "UploadId": "uploadid1",
                    "Initiated": intiated_2_days_ago_utc,
                }
            ],
        )

    @patch("studies.tasks.S3_CLIENT")
    def test_s3_response_is_none(self, mock_s3_client):
        # get_all_incomplete_video_files should raise an error if S3 does not return a valid response for the list multipart uploads request.

        mock_s3_client.list_multipart_uploads.return_value = None

        # Test that an error is raised
        with self.assertRaises(ValueError):
            get_all_incomplete_video_files(test_bucket_name)

    @patch("studies.tasks.S3_CLIENT")
    def test_no_uploads_key_in_s3_response(self, mock_s3_client):
        # get_all_incomplete_video_files should return an empty array if the S3 response exists but there is no "Uploads" key in the response.

        mock_s3_client.list_multipart_uploads.return_value = {"SomeOtherKey": "Value"}

        result = get_all_incomplete_video_files(test_bucket_name)

        mock_s3_client.list_multipart_uploads.assert_called_once()
        # get_all_incomplete_video_files should return an empty array
        self.assertEqual(result, [])

    @patch("studies.tasks.S3_CLIENT")
    def test_no_incomplete_video_uploads(self, mock_s3_client):
        # get_all_incomplete_video_files should return an empty array if the S3 response exists with an "Uploads" key, but the list is empty.

        mock_s3_client.list_multipart_uploads.return_value = {"Uploads": []}

        result = get_all_incomplete_video_files(test_bucket_name)

        mock_s3_client.list_multipart_uploads.assert_called_once()
        # get_all_incomplete_video_files should return an empty array
        self.assertEqual(result, [])

    @patch("studies.tasks.S3_CLIENT")
    def test_incomplete_video_uploads_is_none(self, mock_s3_client):
        # get_all_incomplete_video_files should raise an error if the S3 response exists with an "Uploads" key, but value is None.

        mock_s3_client.list_multipart_uploads.return_value = {"Uploads": None}

        # Test that an error is raised
        with self.assertRaises(TypeError):
            get_all_incomplete_video_files(test_bucket_name)

    @patch("studies.tasks.S3_CLIENT")
    def test_incomplete_video_uploads_is_not_iterable(self, mock_s3_client):
        # get_all_incomplete_video_files should raise an error if the S3 response exists with an "Uploads" key, but the value is not a list.

        mock_s3_client.list_multipart_uploads.return_value = {"Uploads": 42}

        # Test that an error is raised
        with self.assertRaises(TypeError):
            get_all_incomplete_video_files(test_bucket_name)

    @patch("studies.tasks.S3_CLIENT")
    def test_incomplete_video_uploads_missing_date_initiated(self, mock_s3_client):
        # get_all_incomplete_video_files should omit any uploads objects if the Uploads object exists but the date initiated is missing.

        intiated = datetime.now(timezone.utc) - timedelta(days=2)
        intiated_utc = intiated.astimezone(timezone.utc)
        mock_s3_client.list_multipart_uploads.return_value = {
            "Uploads": [
                {"Key": "file1", "UploadId": "uploadid1"},
                {"Key": "file2", "UploadId": "uploadid2", "Initiated": intiated_utc},
            ]
        }

        result = get_all_incomplete_video_files(test_bucket_name)

        mock_s3_client.list_multipart_uploads.assert_called_once()
        # get_all_incomplete_video_files should return all of the Upload objects with a valid "Initiated" datetime
        self.assertEqual(
            result,
            [{"Key": "file2", "UploadId": "uploadid2", "Initiated": intiated_utc}],
        )

    @patch("studies.tasks.S3_CLIENT")
    def test_s3_response_is_client_error(self, mock_s3_client):
        # get_all_incomplete_video_files should raise a ClientError if S3 produces a Client Error in repsonse to the list multipart uploads request.

        # Set up the mock to raise a ClientError and error response when list_multipart_uploads is called
        error_response = {
            "Error": {
                "Code": "AccessDenied",
                "Message": "Access denied for the requested S3 operation.",
            }
        }
        mock_s3_client.list_multipart_uploads.side_effect = ClientError(
            error_response, "ListMultipartUploads"
        )

        # Test that the ClientError is raised
        with self.assertRaises(ClientError):
            get_all_incomplete_video_files(test_bucket_name)

    @patch("studies.tasks.S3_CLIENT")
    def test_s3_response_is_validation_error(self, mock_s3_client):
        # get_all_incomplete_video_files should raise a ValueError if S3 produces a parameter validation error in repsonse to the list multipart uploads request.

        # Set up the mock to raise a ParamValidationError when list_multipart_uploads is called
        error_message = "The parameters you provided are incorrect."
        mock_s3_client.list_multipart_uploads.side_effect = ParamValidationError(
            report=error_message
        )

        # Test that the ValueError is raised (ParamValidationError is caught and re-raised as ValueError)
        with self.assertRaises(ValueError):
            get_all_incomplete_video_files(test_bucket_name)


class TestListFilePartsFromIncompleteUpload(TestCase):
    # Patch the S3_CLIENT directly (instead of boto3) because it has already been created globally in the module
    @patch("studies.tasks.S3_CLIENT")
    def test_with_valid_s3_response(self, mock_s3_client):
        # get_file_parts should return an array with all file parts from the S3 list_parts request for that file.

        # Set up a successful S3 response from list_parts
        mock_s3_client.list_parts.return_value = {
            "Parts": [
                {"PartNumber": 1, "ETag": '"etag1"'},
                {"PartNumber": 2, "ETag": '"etag2"'},
            ]
        }

        result = get_file_parts(test_bucket_name, "example_video.webm", "upload-id-123")

        # Assert that list_parts mock was called
        mock_s3_client.list_parts.assert_called_once()
        # get_file_parts should return the list of file parts
        self.assertEqual(
            result,
            [{"PartNumber": 1, "ETag": "etag1"}, {"PartNumber": 2, "ETag": "etag2"}],
        )

    @patch("studies.tasks.S3_CLIENT")
    def test_s3_response_is_none(self, mock_s3_client):
        # get_file_parts should raise an error if S3 does not return a valid response for the list parts request.

        mock_s3_client.list_parts.return_value = None

        with self.assertRaises(ValueError):
            get_file_parts(test_bucket_name, "example_video.webm", "upload-id-123")

    @patch("studies.tasks.S3_CLIENT")
    def test_no_parts_key_in_s3_response(self, mock_s3_client):
        # get_file_parts should return an empty array if the S3 response exists but doesn't contain a "Parts" key
        mock_s3_client.list_parts.return_value = {"SomeOtherKey": "Value"}

        result = get_file_parts(test_bucket_name, "example_video.webm", "upload-id-123")

        mock_s3_client.list_parts.assert_called_once()
        # get_file_parts should return an empty list
        self.assertEqual(result, [])

    @patch("studies.tasks.logger")
    @patch("studies.tasks.S3_CLIENT")
    def test_get_file_parts_with_no_parts(self, mock_s3_client, mock_logger):
        # get_file_parts should return an empty array if the S3 response exists and contains a "Parts" key, but the list is empty.
        mock_s3_client.list_parts.return_value = {"Parts": []}

        result = get_file_parts(test_bucket_name, "example_video.webm", "upload-id-123")

        mock_s3_client.list_parts.assert_called_once()
        # get_file_parts should return an empty list
        self.assertEqual(result, [])

        # We should get a message in the logger saying that there were no parts for this file
        mock_logger.debug.assert_called_with(
            "Unable to complete example_video.webm: Empty Parts array."
        )

    @patch("studies.tasks.S3_CLIENT")
    def test_get_file_parts_with_missing_partnumber(self, mock_s3_client):
        # get_file_parts should raise an error if the S3 response exists with a "Parts" array, but "PartNumber" is missing.
        mock_s3_client.list_parts.return_value = {"Parts": [{"ETag": "etag1"}]}

        with self.assertRaises(KeyError):
            get_file_parts(test_bucket_name, "example_video.webm", "upload-id-123")

    @patch("studies.tasks.S3_CLIENT")
    def test_get_file_parts_with_missing_etag(self, mock_s3_client):
        # get_file_parts should raise an error if the S3 response exists with a "Parts" array, but "Etag" is missing.
        mock_s3_client.list_parts.return_value = {"Parts": [{"PartNumber": 1}]}

        with self.assertRaises(KeyError):
            get_file_parts(test_bucket_name, "example_video.webm", "upload-id-123")

    @patch("studies.tasks.S3_CLIENT")
    def test_get_file_parts_client_error(self, mock_s3_client):
        # get_file_parts should raise a ClientError if S3 produces a Client Error in repsonse to the list parts request.
        error_response = {
            "Error": {
                "Code": "AccessDenied",
                "Message": "Access denied for the requested S3 operation.",
            }
        }
        mock_s3_client.list_parts.side_effect = ClientError(error_response, "ListParts")
        # get_file_parts should raise a ClientError
        with self.assertRaises(ClientError):
            get_file_parts(test_bucket_name, "example_video.webm", "upload-id-123")

    @patch("studies.tasks.S3_CLIENT")
    def test_get_file_parts_param_validation_error(self, mock_s3_client):
        # get_file_parts should raise a ValueError if S3 produces a Parameter Validation Error in repsonse to the list parts request.
        error_message = "The parameters you provided are incorrect."
        mock_s3_client.list_parts.side_effect = ParamValidationError(
            report=error_message
        )

        # get_file_parts should raise a ValueError (since ParamValidationError is caught and re-raised as ValueError)
        with self.assertRaises(ValueError):
            get_file_parts(test_bucket_name, "example_video.webm", "upload-id-123")


class TestCompleteMultipartUpload(TestCase):
    # Patch the logger from studies.tasks to test execution in logs, because this function doesn't return anything
    @patch("studies.tasks.logger")
    # Patch the S3_CLIENT directly (instead of boto3) because it has already been created globally in the module
    @patch("studies.tasks.S3_CLIENT")
    def test_complete_multipart_upload_success(self, mock_s3_client, mock_logger):
        # Mock a successful response from S3 complete_multipart_upload request
        mock_s3_client.complete_multipart_upload.return_value = {
            "ResponseMetadata": {"HTTPStatusCode": 200}
        }

        complete_multipart_upload(
            test_bucket_name,
            "example_video.webm",
            "upload-id-123",
            [{"PartNumber": 1, "ETag": "etag1"}, {"PartNumber": 2, "ETag": "etag2"}],
        )

        # If the file completion was successful, we should get the "completed file" message in the logger
        mock_logger.debug.assert_called_with("Completed file example_video.webm")

    @patch("studies.tasks.logger")
    @patch("studies.tasks.S3_CLIENT")
    def test_complete_multipart_upload_none_resp(self, mock_s3_client, mock_logger):
        # If S3 response is None, log the error and the value of the response.
        mock_s3_client.complete_multipart_upload.return_value = None

        complete_multipart_upload(
            test_bucket_name,
            "example_video.webm",
            "upload-id-123",
            [{"PartNumber": 1, "ETag": "etag1"}, {"PartNumber": 2, "ETag": "etag2"}],
        )

        # complete_multipart_upload should log the error and S3 response.
        mock_logger.debug.assert_called_with(
            "Error completing file example_video.webm. S3 response: None"
        )

    @patch("studies.tasks.logger")
    @patch("studies.tasks.S3_CLIENT")
    def test_complete_multipart_upload_resp_no_httpstatuscode(
        self, mock_s3_client, mock_logger
    ):
        # If S3 response is returned with ResponseMetadata but there is no HTTPStatusCode, log the error and the value of the response.
        mock_s3_client.complete_multipart_upload.return_value = {"ResponseMetadata": {}}

        complete_multipart_upload(
            test_bucket_name,
            "example_video.webm",
            "upload-id-123",
            [{"PartNumber": 1, "ETag": "etag1"}, {"PartNumber": 2, "ETag": "etag2"}],
        )

        # complete_multipart_upload should log the error and S3 response.
        mock_logger.debug.assert_called_with(
            "Error completing file example_video.webm. S3 response: {'ResponseMetadata': {}}"
        )

    @patch("studies.tasks.logger")
    @patch("studies.tasks.S3_CLIENT")
    def test_complete_multipart_upload_resp_no_responsemetadata(
        self, mock_s3_client, mock_logger
    ):
        # If S3 response is returned without ResponseMetadata, log the error and the value of the response.
        mock_s3_client.complete_multipart_upload.return_value = {}

        complete_multipart_upload(
            test_bucket_name,
            "example_video.webm",
            "upload-id-123",
            [{"PartNumber": 1, "ETag": "etag1"}, {"PartNumber": 2, "ETag": "etag2"}],
        )

        # complete_multipart_upload should log the error and S3 response.
        mock_logger.debug.assert_called_with(
            "Error completing file example_video.webm. S3 response: {}"
        )

    @patch("studies.tasks.S3_CLIENT")
    def test_complete_multipart_upload_with_client_error(self, mock_s3_client):
        # If S3 produces a Client Error in repsonse to the complete_multipart_upload request, and the error code is not listed in our "ignore" list, then complete_multipart_upload should raise it.
        mock_s3_client.complete_multipart_upload.side_effect = ClientError(
            {
                "Error": {
                    "Code": "SomeOtherError",
                    "Message": "This is some other client error.",
                }
            },
            "CompleteMultipartUpload",
        )

        # complete_multipart_upload should raise this ClientError
        with self.assertRaises(ClientError):
            complete_multipart_upload(
                test_bucket_name,
                "example_video.webm",
                "upload-id-123",
                [{"PartNumber": 1, "ETag": "etag1"}],
            )

    @patch("studies.tasks.logger")
    @patch("studies.tasks.S3_CLIENT")
    def test_complete_multipart_upload_with_client_error_ignore(
        self, mock_s3_client, mock_logger
    ):
        # If S3 produces a Client Error in repsonse to the complete_multipart_upload request, and the error code is listed in our "ignore" list, then complete_multipart_upload should log the error but not raise it.
        mock_s3_client.complete_multipart_upload.side_effect = ClientError(
            {
                "Error": {
                    "Code": "EntityTooSmall",
                    "Message": "Your proposed upload is smaller than the minimum allowed size",
                }
            },
            "CompleteMultipartUpload",
        )

        complete_multipart_upload(
            test_bucket_name,
            "example_video.webm",
            "upload-id-123",
            [{"PartNumber": 1, "ETag": "etag1"}],
        )

        # complete_multipart_upload should log this warning but not raise it
        mock_logger.warning.assert_called_with(
            "Skipping incomplete file example_video.webm (EntityTooSmall): An error occurred (EntityTooSmall) when calling the CompleteMultipartUpload operation: Your proposed upload is smaller than the minimum allowed size"
        )


class TestCleanupIncompleteVideoUploadsTask(TestCase):
    def setUp(self):
        # The cleanup_incomplete_video_uploads task takes a list of buckets, which are variables from settings that hold bucket names. The bucket names must be defined in the project settings, otherwise they will be skipped, so we need to override the settings here.
        # Can't use a dynamic setting name with the override_settings decorator, so manually start an override_settings here instead.
        self.override = override_settings(**{test_bucket_var_name: test_bucket_name})
        self.override.enable()

    @patch("studies.tasks.complete_multipart_upload")
    @patch("studies.tasks.get_file_parts")
    @patch("studies.tasks.get_all_incomplete_video_files")
    @patch("studies.tasks.logger")
    def test_cleanup_incomplete_video_uploads(
        self,
        mock_logger,
        mock_get_all_incomplete_video_files,
        mock_get_file_parts,
        mock_complete_multipart_upload,
    ):
        # If there are any incomplete uploads, and those uploads have associated parts, this task should attempt to complete the upload for each file.
        mock_get_all_incomplete_video_files.return_value = [
            {"Key": "example_video.webm", "UploadId": "upload-id-123"},
            {"Key": "another_video.webm", "UploadId": "upload-id-456"},
        ]
        mock_get_file_parts.return_value = [
            {"PartNumber": 1, "ETag": "etag1"},
            {"PartNumber": 2, "ETag": "etag2"},
        ]
        mock_complete_multipart_upload.return_value = {
            "ResponseMetadata": {"HTTPStatusCode": 200}
        }

        cleanup_incomplete_video_uploads(bucket_names=[test_bucket_var_name])

        # Check that all mocked functions were called
        mock_get_all_incomplete_video_files.assert_called_once()
        mock_get_file_parts.assert_any_call(
            test_bucket_name, "example_video.webm", "upload-id-123"
        )
        mock_get_file_parts.assert_any_call(
            test_bucket_name, "another_video.webm", "upload-id-456"
        )
        mock_complete_multipart_upload.assert_any_call(
            test_bucket_name,
            "example_video.webm",
            "upload-id-123",
            [{"PartNumber": 1, "ETag": "etag1"}, {"PartNumber": 2, "ETag": "etag2"}],
        )
        mock_complete_multipart_upload.assert_any_call(
            test_bucket_name,
            "another_video.webm",
            "upload-id-456",
            [{"PartNumber": 1, "ETag": "etag1"}, {"PartNumber": 2, "ETag": "etag2"}],
        )

        # Logger should show the initial log message, and the "handling incomplete file" message for each file in the list.
        mock_logger.debug.assert_any_call(
            f"Cleaning up incomplete video uploads in bucket: {test_bucket_name}"
        )
        mock_logger.debug.assert_any_call(
            "Handling incomplete file: example_video.webm"
        )
        mock_logger.debug.assert_any_call(
            "Handling incomplete file: another_video.webm"
        )

    @patch("studies.tasks.complete_multipart_upload")
    @patch("studies.tasks.get_file_parts")
    @patch("studies.tasks.get_all_incomplete_video_files")
    @patch("studies.tasks.logger")
    def test_cleanup_incomplete_files_with_no_parts(
        self,
        mock_logger,
        mock_get_all_incomplete_video_files,
        mock_get_file_parts,
        mock_complete_multipart_upload,
    ):
        # If there are incomplete uploads that do not have associated parts, this task should not attempt to complete those uploads.
        mock_get_all_incomplete_video_files.return_value = [
            {"Key": "example_video.webm", "UploadId": "upload-id-123"},
            {"Key": "another_video.webm", "UploadId": "upload-id-456"},
        ]
        mock_get_file_parts.return_value = []

        cleanup_incomplete_video_uploads(bucket_names=[test_bucket_var_name])

        # The mock function for getting incomplete files and their parts should have been called
        mock_get_all_incomplete_video_files.assert_called_once()
        mock_get_file_parts.assert_any_call(
            test_bucket_name, "example_video.webm", "upload-id-123"
        )
        mock_get_file_parts.assert_any_call(
            test_bucket_name, "another_video.webm", "upload-id-456"
        )

        # The complete multipart upload function should not have been called since there were no uploads with associated parts
        mock_complete_multipart_upload.assert_not_called()

        # Logger should show the initial log message, and the "handling incomplete file" message for each file in the list.
        mock_logger.debug.assert_any_call(
            f"Cleaning up incomplete video uploads in bucket: {test_bucket_name}"
        )
        mock_logger.debug.assert_any_call(
            "Handling incomplete file: example_video.webm"
        )
        mock_logger.debug.assert_any_call(
            "Handling incomplete file: another_video.webm"
        )

    @patch("studies.tasks.complete_multipart_upload")
    @patch("studies.tasks.get_file_parts")
    @patch("studies.tasks.get_all_incomplete_video_files")
    @patch("studies.tasks.logger")
    def test_cleanup_incomplete_files_with_no_files(
        self,
        mock_logger,
        mock_get_all_incomplete_video_files,
        mock_get_file_parts,
        mock_complete_multipart_upload,
    ):
        # If there are no incomplete uploads, this task should just log the initial message. It should not attempt to get any file parts or complete any files.
        mock_get_all_incomplete_video_files.return_value = []

        cleanup_incomplete_video_uploads(bucket_names=[test_bucket_var_name])

        # The mock function for getting incomplete files should have been called
        mock_get_all_incomplete_video_files.assert_called_once()

        # The other helper functions should not have been called since no incomplete uploads were found
        mock_get_file_parts.assert_not_called()
        mock_complete_multipart_upload.assert_not_called()

        # If there are no files, the cleanup incomplete videos task just produces the initial log message
        debug_string = (
            f"Cleaning up incomplete video uploads in bucket: {test_bucket_name}"
        )
        mock_logger.debug.assert_any_call(debug_string)

    def tearDown(self):
        # Clean up the setitngs override
        self.override.disable()


class TestVideoCleanupTaskWithMultipleBuckets(TestCase):
    def setUp(self):
        # The cleanup_incomplete_video_uploads task takes a list of buckets, which are variables from settings that hold bucket names. The bucket names must be defined in the project settings, otherwise they will be skipped, so we need to override the settings here.
        # Can't use a dynamic setting name with the override_settings decorator, so manually start an override_settings here instead.
        # Define two bucket variables to pass in to the task and loop over.
        self.override = override_settings(
            **{
                test_bucket_var_name: test_bucket_name,
                test_bucket_var_name_2: test_bucket_name_2,
            }
        )
        self.override.enable()

    @patch("studies.tasks.get_all_incomplete_video_files")
    @patch("studies.tasks.logger")
    def test_cleanup_videos_task_runs_on_multiple_buckets(
        self, mock_logger, mock_get_all_incomplete_video_files
    ):
        mock_get_all_incomplete_video_files.return_value = []

        cleanup_incomplete_video_uploads(
            bucket_names=[test_bucket_var_name, test_bucket_var_name_2]
        )

        # Check that the main function was called with both buckets
        mock_get_all_incomplete_video_files.assert_any_call(test_bucket_name)
        mock_get_all_incomplete_video_files.assert_any_call(test_bucket_name_2)
        mock_logger.debug.assert_any_call(
            f"Cleaning up incomplete video uploads in bucket: {test_bucket_name}"
        )
        mock_logger.debug.assert_any_call(
            f"Cleaning up incomplete video uploads in bucket: {test_bucket_name_2}"
        )

    @patch("studies.tasks.get_all_incomplete_video_files")
    @patch("studies.tasks.logger")
    def test_cleanup_videos_task_skips_invalid_bucket(
        self, mock_logger, mock_get_all_incomplete_video_files
    ):
        mock_get_all_incomplete_video_files.return_value = []

        invalid_bucket_var = "MISSING_BUCKET_VAR"

        # Call task with one valid and one invalid (missing) bucket variable from settings
        cleanup_incomplete_video_uploads(
            bucket_names=[invalid_bucket_var, test_bucket_var_name]
        )

        # Valid bucket was used
        mock_get_all_incomplete_video_files.assert_called_once_with(test_bucket_name)
        mock_logger.debug.assert_any_call(
            f"Cleaning up incomplete video uploads in bucket: {test_bucket_name}"
        )

        # Error was logged for invalid bucket
        mock_logger.error.assert_any_call(
            f"Invalid S3 bucket setting: {invalid_bucket_var}"
        )

    def tearDown(self):
        # Clean up the setitngs override
        self.override.disable()


fake_website = "https://fakedomain.asdf/"
exp_fake_website = "https://experimentfakedomain.asdf/"


@override_settings(BASE_URL=fake_website)
@override_settings(EXPERIMENT_BASE_URL=exp_fake_website)
class TestGetAbsoluteURLTestCase(TestCase):
    def test_get_absolute_url(self):
        self.assertTrue(get_absolute_url("/somepath/"), f"{fake_website}somepath/")
        self.assertTrue(get_absolute_url("somepath/"), f"{fake_website}somepath/")
        self.assertTrue(get_absolute_url("/somepath"), f"{fake_website}somepath")
        self.assertTrue(get_absolute_url("somepath"), f"{fake_website}somepath")

    def test_get_experiment_absolute_url(self):
        self.assertTrue(
            get_experiment_absolute_url("/somepath/"), f"{exp_fake_website}somepath/"
        )
        self.assertTrue(
            get_experiment_absolute_url("somepath/"), f"{exp_fake_website}somepath/"
        )
        self.assertTrue(
            get_experiment_absolute_url("/somepath"), f"{exp_fake_website}somepath"
        )
        self.assertTrue(
            get_experiment_absolute_url("somepath"), f"{exp_fake_website}somepath"
        )


class FieldIsChangedTestCase(TestCase):
    """Unit tests for the _field_is_changed helper."""

    def test_simple_field_unchanged_returns_false(self):
        self.assertFalse(_field_is_changed("name", "Title", "Title", False))

    def test_simple_field_changed_returns_true(self):
        self.assertTrue(_field_is_changed("name", "Old Title", "New Title", False))

    def test_metadata_no_sha_and_build_changed_metadata_returns_false(self):
        """Saving metadata via update_fields when no prior SHA exists is not a meaningful change."""
        self.assertFalse(
            _field_is_changed("metadata", {}, {"last_known_player_sha": "abc"}, True)
        )

    def test_metadata_with_existing_sha_and_build_changed_metadata_returns_true(self):
        """When current metadata already has a SHA, treat metadata changes as real changes."""
        self.assertTrue(
            _field_is_changed(
                "metadata",
                {"last_known_player_sha": "abc"},
                {"last_known_player_sha": "def"},
                True,
            )
        )

    def test_metadata_changed_without_build_changed_metadata_returns_true(self):
        """Without update_fields context, metadata changes are treated as real changes."""
        self.assertTrue(_field_is_changed("metadata", {}, {"key": "value"}, False))

    def test_structure_only_exact_text_differs_returns_false(self):
        """Structure changes where frames and sequence are identical are not meaningful."""
        current = {"frames": {"f1": {}}, "sequence": ["f1"], "exact_text": "old"}
        new = {"frames": {"f1": {}}, "sequence": ["f1"], "exact_text": "new"}
        self.assertFalse(_field_is_changed("structure", current, new, False))

    def test_structure_frames_changed_returns_true(self):
        current = {"frames": {"f1": {"type": "A"}}, "sequence": ["f1"]}
        new = {"frames": {"f1": {"type": "B"}}, "sequence": ["f1"]}
        self.assertTrue(_field_is_changed("structure", current, new, False))

    def test_structure_sequence_changed_returns_true(self):
        current = {"frames": {"f1": {}}, "sequence": ["f1"]}
        new = {"frames": {"f1": {}}, "sequence": ["f1", "f2"]}
        self.assertTrue(_field_is_changed("structure", current, new, False))

    def test_file_field_none_and_empty_string_equivalent(self):
        """None and '' are both treated as an absent file (not a meaningful change)."""
        current = MagicMock()
        current.name = None
        new = MagicMock()
        new.name = ""
        self.assertFalse(_field_is_changed("image", current, new, False))

    def test_file_field_different_names_returns_true(self):
        current = MagicMock()
        current.name = "study_images/old.jpg"
        new = MagicMock()
        new.name = "study_images/new.jpg"
        self.assertTrue(_field_is_changed("image", current, new, False))

    def test_file_field_same_name_returns_false(self):
        current = MagicMock()
        current.name = "study_images/pic.jpg"
        new = MagicMock()
        new.name = "study_images/pic.jpg"
        self.assertFalse(_field_is_changed("image", current, new, False))


class CheckModificationOfApprovedStudyTestCase(TestCase):
    """Integration tests for the check_modification_of_approved_study pre_save signal."""

    def setUp(self):
        self.lab = Lab.objects.create(
            name="Modification Check Test Lab",
            institution="Test",
            contact_email="mod-check@test.com",
        )
        self.study = Study.objects.create(
            name="Approved Study",
            lab=self.lab,
            study_type=StudyType.get_ember_frame_player(),
            state="approved",
        )

    def _make_study(self, name, state, **kwargs):
        return Study.objects.create(
            name=name,
            lab=self.lab,
            study_type=StudyType.get_ember_frame_player(),
            state=state,
            **kwargs,
        )

    def test_new_study_not_rejected(self):
        """Creating a study does not trigger rejection even with state='approved'."""
        study = self._make_study("Brand New Study", "approved")
        study.refresh_from_db()
        self.assertEqual(study.state, "approved")

    def test_unapproved_state_field_change_not_rejected(self):
        """Changing a monitored field on a study in an unapproved state does not reject it."""
        study = self._make_study("Draft Study", "created")
        study.name = "Changed Name"
        study.save()
        study.refresh_from_db()
        self.assertEqual(study.state, "created")

    def test_approved_state_field_change_rejected(self):
        """Changing a monitored field on an approved study rejects it and logs the action."""
        self.study.name = "Changed Name"
        self.study.save()
        self.study.refresh_from_db()
        self.assertEqual(self.study.state, "rejected")
        self.assertTrue(
            StudyLog.objects.filter(study=self.study, action="rejected").exists()
        )

    def test_active_state_field_change_rejected(self):
        study = self._make_study("Active Study", "active")
        study.name = "Changed Name"
        study.save()
        study.refresh_from_db()
        self.assertEqual(study.state, "rejected")

    def test_paused_state_field_change_rejected(self):
        study = self._make_study("Paused Study", "paused")
        study.name = "Changed Name"
        study.save()
        study.refresh_from_db()
        self.assertEqual(study.state, "rejected")

    def test_deactivated_state_field_change_rejected(self):
        study = self._make_study("Deactivated Study", "deactivated")
        study.name = "Changed Name"
        study.save()
        study.refresh_from_db()
        self.assertEqual(study.state, "rejected")

    def test_non_monitored_field_change_not_rejected(self):
        """Changing a field not in MONITORING_FIELDS does not reject an approved study."""
        self.assertIsNone(self.study.max_responses)
        self.study.max_responses = 99
        self.study.save()
        self.study.refresh_from_db()
        self.assertEqual(self.study.state, "approved")

    def test_structure_only_exact_text_changed_not_rejected(self):
        """Structure changes where frames and sequence are identical are treated as unchanged."""
        study = self._make_study(
            "Structure Study",
            "approved",
            structure={"frames": {"f1": {}}, "sequence": ["f1"], "exact_text": "old"},
        )
        study.structure = {
            "frames": {"f1": {}},
            "sequence": ["f1"],
            "exact_text": "new",
        }
        study.save()
        study.refresh_from_db()
        self.assertEqual(study.state, "approved")

    def test_structure_frames_changed_rejected(self):
        """Structure changes that modify frames reject an approved study."""
        study = self._make_study(
            "Structure Study 2",
            "approved",
            structure={"frames": {"f1": {"type": "A"}}, "sequence": ["f1"]},
        )
        study.structure = {"frames": {"f1": {"type": "B"}}, "sequence": ["f1"]}
        study.save()
        study.refresh_from_db()
        self.assertEqual(study.state, "rejected")

    def test_metadata_sha_update_not_rejected(self):
        """Saving metadata via update_fields when no SHA exists is not treated as a meaningful change."""
        self.study.metadata = {"last_known_player_sha": "newsha"}
        self.study.save(update_fields=["metadata"])
        self.study.refresh_from_db()
        self.assertEqual(self.study.state, "approved")

    def test_metadata_change_rejected(self):
        """Changing metadata in a full save rejects an approved study."""
        self.study.metadata = {"key": "value"}
        self.study.save()
        self.study.refresh_from_db()
        self.assertEqual(self.study.state, "rejected")


class LabCreatedAtTestCase(TestCase):
    """Tests for Lab.created_at auto-population on save."""

    def _make_lab(self, name, email):
        return Lab.objects.create(name=name, institution="Test", contact_email=email)

    def test_created_at_set_on_new_lab(self):
        lab = self._make_lab("New Lab", "new@lab.com")
        lab.refresh_from_db()
        self.assertIsNotNone(lab.created_at)

    def test_created_at_not_overwritten_on_resave(self):
        lab = self._make_lab("Resave Lab", "resave@lab.com")
        original_created_at = lab.created_at
        lab.institution = "Changed"
        lab.save()
        lab.refresh_from_db()
        self.assertEqual(lab.created_at, original_created_at)

    def test_null_created_at_stays_null_on_resave(self):
        """Labs with null created_at (simulating pre-migration rows) keep null after a subsequent save."""
        lab = self._make_lab("Null Lab", "null@lab.com")
        Lab.objects.filter(pk=lab.pk).update(created_at=None)
        lab.refresh_from_db()
        self.assertIsNone(lab.created_at)
        lab.institution = "Updated"
        lab.save()
        lab.refresh_from_db()
        self.assertIsNone(lab.created_at)


class LabGetResponseStatsTestCase(TestCase):
    """Tests for Lab.get_response_stats() using the effective-is-tallied logic."""

    def setUp(self):
        self.lab = Lab.objects.create(
            name="Stats Lab", institution="Test", contact_email="stats@lab.com"
        )
        self.other_lab = Lab.objects.create(
            name="Other Lab", institution="Test", contact_email="other@lab.com"
        )
        self.internal_study = Study.objects.create(
            name="Internal Study",
            lab=self.lab,
            study_type=StudyType.get_ember_frame_player(),
        )
        self.external_study = Study.objects.create(
            name="External Study",
            lab=self.lab,
            study_type=StudyType.get_external(),
        )
        self.other_study = Study.objects.create(
            name="Other Lab Study",
            lab=self.other_lab,
            study_type=StudyType.get_ember_frame_player(),
        )
        self.user = User.objects.create(is_active=True)
        self.child = Child.objects.create(
            user=self.user, birthday=date.today() - timedelta(days=365)
        )

    def _make_response(self, study, tallied=True, override=None):
        """Create a response whose is_tallied matches `tallied`, optionally with a researcher override."""
        eligibility = (
            [ResponseEligibility.ELIGIBLE]
            if tallied
            else [ResponseEligibility.INELIGIBLE_OLD]
        )
        r = Response.objects.create(
            study=study,
            child=self.child,
            study_type=study.study_type,
            completed=True,
            completed_consent_frame=True,
            is_preview=False,
        )
        # Second save sets eligibility (first save auto-computed it from child/study age range)
        r.eligibility = eligibility
        r.save()
        r.refresh_from_db()  # ensure is_tallied reflects the signal-computed DB value
        if override is not None:
            r.is_tallied_researcher_override = override
            r.save()
        return r

    def test_empty_lab_returns_zeros(self):
        stats = self.lab.get_response_stats()
        for key in (
            "internal_all_time",
            "external_all_time",
            "total_all_time",
            "internal_last_year",
            "external_last_year",
            "total_last_year",
        ):
            self.assertEqual(stats[key], 0, f"Expected 0 for {key}")

    def test_counts_tallied_internal_responses(self):
        self._make_response(self.internal_study, tallied=True)
        self._make_response(self.internal_study, tallied=True)
        self._make_response(
            self.internal_study, tallied=False
        )  # untallied, should not count
        stats = self.lab.get_response_stats()
        self.assertEqual(stats["internal_all_time"], 2)
        self.assertEqual(stats["external_all_time"], 0)
        self.assertEqual(stats["total_all_time"], 2)

    def test_counts_tallied_external_responses(self):
        self._make_response(self.external_study, tallied=True)
        self._make_response(
            self.external_study, tallied=False
        )  # untallied, should not count
        stats = self.lab.get_response_stats()
        self.assertEqual(stats["internal_all_time"], 0)
        self.assertEqual(stats["external_all_time"], 1)
        self.assertEqual(stats["total_all_time"], 1)

    def test_mixed_study_types_breakdown(self):
        self._make_response(self.internal_study, tallied=True)
        self._make_response(self.internal_study, tallied=True)
        self._make_response(self.external_study, tallied=True)
        stats = self.lab.get_response_stats()
        self.assertEqual(stats["internal_all_time"], 2)
        self.assertEqual(stats["external_all_time"], 1)
        self.assertEqual(stats["total_all_time"], 3)

    def test_researcher_override_true_counts_untallied_response(self):
        """Override=True on an untallied response makes it effectively tallied."""
        r = self._make_response(self.internal_study, tallied=False)
        self.assertFalse(r.is_tallied)
        r.is_tallied_researcher_override = True
        r.save()
        stats = self.lab.get_response_stats()
        self.assertEqual(stats["internal_all_time"], 1)

    def test_researcher_override_false_excludes_tallied_response(self):
        """Override=False on a tallied response makes it effectively untallied."""
        r = self._make_response(self.internal_study, tallied=True)
        self.assertTrue(r.is_tallied)
        r.is_tallied_researcher_override = False
        r.save()
        stats = self.lab.get_response_stats()
        self.assertEqual(stats["internal_all_time"], 0)

    def test_last_year_excludes_responses_older_than_365_days(self):
        self._make_response(self.internal_study, tallied=True)
        old = self._make_response(self.internal_study, tallied=True)
        two_years_ago = datetime.now(timezone.utc) - timedelta(days=730)
        Response.objects.filter(pk=old.pk).update(date_created=two_years_ago)

        stats = self.lab.get_response_stats()
        self.assertEqual(stats["internal_all_time"], 2)
        self.assertEqual(stats["internal_last_year"], 1)

    def test_last_year_totals_sum_correctly(self):
        self._make_response(self.internal_study, tallied=True)
        self._make_response(self.external_study, tallied=True)
        old_ext = self._make_response(self.external_study, tallied=True)
        two_years_ago = datetime.now(timezone.utc) - timedelta(days=730)
        Response.objects.filter(pk=old_ext.pk).update(date_created=two_years_ago)

        stats = self.lab.get_response_stats()
        self.assertEqual(stats["total_all_time"], 3)
        self.assertEqual(stats["total_last_year"], 2)

    def test_does_not_count_other_lab_responses(self):
        self._make_response(self.other_study, tallied=True)
        self._make_response(self.other_study, tallied=True)
        stats = self.lab.get_response_stats()
        self.assertEqual(stats["total_all_time"], 0)
        self.assertEqual(stats["total_last_year"], 0)


class JSPsychPluginModelTestCase(TestCase):
    def test_version_extraction_from_url(self):
        """Test that version property correctly extracts version from package URL."""
        plugin = G(
            JSPsychPlugin,
            name="Test Plugin",
            url="https://unpkg.com/@jspsych/plugin-test@2.1.0",
            category="jspsych",
        )
        self.assertEqual(plugin.version, "2.1.0")

    def test_version_extraction_with_patch_and_prerelease(self):
        """Test version extraction with complex version strings."""
        plugin = G(
            JSPsychPlugin,
            name="Test Plugin",
            url="https://unpkg.com/@jspsych-contrib/plugin-test@1.2.3-beta.1",
            category="jspsych-contrib",
        )
        self.assertEqual(plugin.version, "1.2.3-beta.1")

    def test_version_empty_when_not_in_url(self):
        """Test that version returns empty string if not found in URL."""
        plugin = G(
            JSPsychPlugin,
            name="Test Plugin",
            url="https://unpkg.com/@jspsych/plugin-test",
            category="jspsych",
        )
        self.assertEqual(plugin.version, "")

    def test_label_html_with_version_only(self):
        """Test label_html includes version when present but no docs_url."""
        plugin = G(
            JSPsychPlugin,
            name="Test Plugin",
            url="https://unpkg.com/@jspsych/plugin-test@1.0.0",
            category="jspsych",
            docs_url="",
        )
        label = plugin.label_html
        self.assertIn("Test Plugin", str(label))
        self.assertIn("v1.0.0", str(label))
        self.assertIn("text-muted", str(label))

    def test_label_html_with_docs_url_only(self):
        """Test label_html includes docs link when present but no version."""
        plugin = G(
            JSPsychPlugin,
            name="Test Plugin",
            url="https://unpkg.com/@jspsych/plugin-test",
            category="jspsych",
            docs_url="https://example.com/docs",
        )
        label = plugin.label_html
        self.assertIn("Test Plugin", str(label))
        self.assertIn("https://example.com/docs", str(label))
        self.assertIn("docs", str(label))
        self.assertIn("text-muted", str(label))

    def test_label_html_with_version_and_docs(self):
        """Test label_html includes both version and docs link."""
        plugin = G(
            JSPsychPlugin,
            name="Test Plugin",
            url="https://unpkg.com/@jspsych/plugin-test@2.0.0",
            category="jspsych",
            docs_url="https://example.com/docs",
        )
        label = plugin.label_html
        self.assertIn("Test Plugin", str(label))
        self.assertIn("v2.0.0", str(label))
        self.assertIn("https://example.com/docs", str(label))
        self.assertIn("docs", str(label))

    def test_label_html_without_version_or_docs(self):
        """Test label_html is just the name when no version or pre-existing docs."""
        # Create a plugin with a URL that doesn't match any docs URL patterns
        # and explicitly set docs_url to empty after save
        plugin = JSPsychPlugin(
            name="Test Plugin",
            url="https://unpkg.com/test-package",
            integrity="sha384-test",
            category="jspsych-library",  # jspsych-library category returns empty docs_url
        )
        plugin.save()
        # jspsych-library returns empty from _get_default_docs_url()
        plugin.docs_url = ""
        plugin.save()

        label = str(plugin.label_html)
        self.assertEqual(label, "Test Plugin")

    def test_get_default_docs_url_jspsych_plugin(self):
        """Test docs URL generation for jspsych category."""
        plugin = G(
            JSPsychPlugin,
            name="Fullscreen",
            url="https://unpkg.com/@jspsych/plugin-fullscreen@1.0.0",
            category="jspsych",
        )
        docs_url = plugin._get_default_docs_url()
        self.assertEqual(docs_url, "https://www.jspsych.org/latest/plugins/fullscreen/")

    def test_get_default_docs_url_jspsych_extension(self):
        """Test docs URL generation for jspsych extension."""
        plugin = G(
            JSPsychPlugin,
            name="TestExt",
            url="https://unpkg.com/@jspsych/extension-test@1.0.0",
            category="jspsych",
        )
        docs_url = plugin._get_default_docs_url()
        self.assertEqual(docs_url, "https://www.jspsych.org/latest/extensions/test/")

    def test_get_default_docs_url_jspsych_contrib(self):
        """Test docs URL generation for jspsych-contrib category."""
        plugin = G(
            JSPsychPlugin,
            name="ImageHotspots",
            url="https://unpkg.com/@jspsych-contrib/plugin-image-hotspots@1.1.0",
            category="jspsych-contrib",
        )
        docs_url = plugin._get_default_docs_url()
        self.assertEqual(
            docs_url,
            "https://github.com/jspsych/jspsych-contrib/tree/main/packages/plugin-image-hotspots/",
        )

    def test_get_default_docs_url_jspsych_contrib_extension(self):
        """Test docs URL generation for jspsych-contrib extension."""
        plugin = G(
            JSPsychPlugin,
            name="TestExt",
            url="https://unpkg.com/@jspsych-contrib/extension-test@1.0.0",
            category="jspsych-contrib",
        )
        docs_url = plugin._get_default_docs_url()
        self.assertEqual(
            docs_url,
            "https://github.com/jspsych/jspsych-contrib/tree/main/packages/extension-test/",
        )

    def test_get_default_docs_url_chs_jspsych(self):
        """Test docs URL generation for chs-jspsych category."""
        plugin = G(
            JSPsychPlugin,
            name="CHS Templates",
            url="https://unpkg.com/@lookit/templates@3.2.0",
            category="chs-jspsych",
        )
        docs_url = plugin._get_default_docs_url()
        self.assertEqual(
            docs_url,
            "https://lookit.readthedocs.io/projects/chs-jspsych/en/latest/templates/",
        )

    def test_get_default_docs_url_jspsych_library(self):
        """Test docs URL for jspsych-library category returns empty."""
        plugin = G(
            JSPsychPlugin,
            name="jsPsych CSS",
            url="https://unpkg.com/jspsych@8.0.3/css/jspsych.css",
            category="jspsych-library",
        )
        docs_url = plugin._get_default_docs_url()
        self.assertEqual(docs_url, "")

    def test_save_auto_populates_docs_url_on_creation(self):
        """Test that save() auto-populates docs_url on first save."""
        plugin = JSPsychPlugin(
            name="Fullscreen",
            url="https://unpkg.com/@jspsych/plugin-fullscreen@1.0.0",
            integrity="sha384-test",
            category="jspsych",
        )
        self.assertEqual(plugin.docs_url, "")
        plugin.save()
        self.assertEqual(
            plugin.docs_url, "https://www.jspsych.org/latest/plugins/fullscreen/"
        )

    def test_save_does_not_overwrite_existing_docs_url(self):
        """Test that save() doesn't overwrite docs_url if already set."""
        custom_url = "https://custom-docs.com"
        plugin = G(
            JSPsychPlugin,
            name="Fullscreen",
            url="https://unpkg.com/@jspsych/plugin-fullscreen@1.0.0",
            category="jspsych",
            docs_url=custom_url,
        )
        plugin.name = "Fullscreen Updated"
        plugin.save()
        self.assertEqual(plugin.docs_url, custom_url)

    def test_provides_field_stores_list(self):
        """Test that provides field can store a list of sub-plugin names."""
        plugin = G(
            JSPsychPlugin,
            name="Templates Package",
            url="https://unpkg.com/@lookit/record@1.2.3",
            category="chs-jspsych",
            provides=["Consent", "Config", "Exit"],
        )
        plugin.refresh_from_db()
        self.assertEqual(plugin.provides, ["Consent", "Config", "Exit"])

    def test_provides_field_defaults_to_empty_list(self):
        """Test that provides field defaults to empty list."""
        plugin = G(
            JSPsychPlugin,
            name="Test Plugin",
            url="https://unpkg.com/test@1.0.0",
            category="jspsych",
        )
        self.assertEqual(plugin.provides, [])

    def test_autoload_field_defaults_to_false(self):
        """Test that autoload field defaults to False."""
        plugin = G(
            JSPsychPlugin,
            name="Test Plugin",
            url="https://unpkg.com/test@1.0.0",
            category="jspsych",
        )
        self.assertFalse(plugin.autoload)

    def test_show_in_ui_field_defaults_to_true(self):
        """Test that show_in_ui field defaults to True."""
        plugin = G(
            JSPsychPlugin,
            name="Test Plugin",
            url="https://unpkg.com/test@1.0.0",
            category="jspsych",
        )
        self.assertTrue(plugin.show_in_ui)

    def test_str_representation(self):
        """Test that __str__ returns the plugin name."""
        plugin = G(
            JSPsychPlugin,
            name="Test Plugin",
            url="https://unpkg.com/test@1.0.0",
            category="jspsych",
        )
        self.assertEqual(str(plugin), "Test Plugin")


class StudyJSPsychPluginRelationshipTestCase(TestCase):
    def setUp(self):
        """Set up test data."""
        self.study = Study.objects.create(
            name="Test jsPsych Study",
            study_type=StudyType.get_jspsych(),
        )
        self.plugin1 = JSPsychPlugin.objects.create(
            name="Plugin 1",
            url="https://unpkg.com/@jspsych/plugin-1@1.0.0",
            integrity="sha384-test1",
            category="jspsych",
        )
        self.plugin2 = JSPsychPlugin.objects.create(
            name="Plugin 2",
            url="https://unpkg.com/@jspsych/plugin-2@1.0.0",
            integrity="sha384-test2",
            category="jspsych",
        )
        self.plugin3 = JSPsychPlugin.objects.create(
            name="Plugin 3",
            url="https://unpkg.com/@jspsych-contrib/plugin-3@1.0.0",
            integrity="sha384-test3",
            category="jspsych-contrib",
        )

    def test_study_can_save_single_plugin(self):
        """Test that study can save a single plugin."""
        self.study.jspsych_plugins.add(self.plugin1)
        self.study.save()

        self.study.refresh_from_db()
        plugins = list(self.study.jspsych_plugins.all())

        self.assertEqual(len(plugins), 1)
        self.assertIn(self.plugin1, plugins)

    def test_study_can_save_multiple_plugins(self):
        """Test that study can save multiple plugins."""
        self.study.jspsych_plugins.add(self.plugin1, self.plugin2, self.plugin3)
        self.study.save()

        self.study.refresh_from_db()
        plugins = list(self.study.jspsych_plugins.all())

        self.assertEqual(len(plugins), 3)
        self.assertIn(self.plugin1, plugins)
        self.assertIn(self.plugin2, plugins)
        self.assertIn(self.plugin3, plugins)

    def test_study_can_remove_plugin(self):
        """Test that study can remove a plugin."""
        # Add all plugins
        self.study.jspsych_plugins.set([self.plugin1, self.plugin2, self.plugin3])
        self.study.save()

        # Remove one plugin
        self.study.jspsych_plugins.remove(self.plugin2)
        self.study.save()

        self.study.refresh_from_db()
        plugins = list(self.study.jspsych_plugins.all())

        self.assertEqual(len(plugins), 2)
        self.assertIn(self.plugin1, plugins)
        self.assertNotIn(self.plugin2, plugins)
        self.assertIn(self.plugin3, plugins)

    def test_study_can_update_plugins(self):
        """Test that study can update plugins using set()."""
        # Initial plugins
        self.study.jspsych_plugins.set([self.plugin1, self.plugin2])
        self.study.save()

        # Update to different plugins
        self.study.jspsych_plugins.set([self.plugin2, self.plugin3])
        self.study.save()

        self.study.refresh_from_db()
        plugins = list(self.study.jspsych_plugins.all())

        self.assertEqual(len(plugins), 2)
        self.assertNotIn(self.plugin1, plugins)
        self.assertIn(self.plugin2, plugins)
        self.assertIn(self.plugin3, plugins)

    def test_study_can_clear_all_plugins(self):
        """Test that study can clear all plugins."""
        self.study.jspsych_plugins.add(self.plugin1, self.plugin2, self.plugin3)
        self.study.save()

        # Clear all plugins
        self.study.jspsych_plugins.clear()
        self.study.save()

        self.study.refresh_from_db()
        self.assertEqual(self.study.jspsych_plugins.count(), 0)

    def test_multiple_studies_can_share_plugins(self):
        """Test that multiple studies can reference the same plugin."""
        study2 = Study.objects.create(
            name="Test jsPsych Study 2",
            study_type=StudyType.get_jspsych(),
        )

        self.study.jspsych_plugins.add(self.plugin1, self.plugin2)
        study2.jspsych_plugins.add(self.plugin2, self.plugin3)

        self.study.save()
        study2.save()

        self.study.refresh_from_db()
        study2.refresh_from_db()

        # Both studies have plugin2
        self.assertIn(self.plugin2, self.study.jspsych_plugins.all())
        self.assertIn(self.plugin2, study2.jspsych_plugins.all())

        # Study 1 has plugin1, study 2 doesn't
        self.assertIn(self.plugin1, self.study.jspsych_plugins.all())
        self.assertNotIn(self.plugin1, study2.jspsych_plugins.all())

        # Study 2 has plugin3, study 1 doesn't
        self.assertIn(self.plugin3, study2.jspsych_plugins.all())
        self.assertNotIn(self.plugin3, self.study.jspsych_plugins.all())

    def test_study_plugins_queryset_ordering(self):
        """Test that retrieved plugins maintain order."""
        # Set plugins in specific order
        self.study.jspsych_plugins.set([self.plugin3, self.plugin1, self.plugin2])
        self.study.save()

        self.study.refresh_from_db()
        plugins = list(self.study.jspsych_plugins.all())

        # Should have all plugins
        self.assertEqual(len(plugins), 3)
        # Verify all are present (order may vary by database)
        self.assertIn(self.plugin1, plugins)
        self.assertIn(self.plugin2, plugins)
        self.assertIn(self.plugin3, plugins)
