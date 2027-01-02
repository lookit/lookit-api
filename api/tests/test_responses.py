import json
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django_dynamic_fixture import G
from guardian.shortcuts import assign_perm
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models import Child, DemographicData, User
from studies.models import ConsentRuling, Lab, Response, Study, StudyType
from studies.permissions import LabPermission, StudyPermission
from studies.serializers import ResponseWriteableSerializer
from web.models import BlockRule, ParticipationBlockRecord

BLOCKED_IP = "203.0.113.7"
OTHER_IP = "198.51.100.1"


class ResponseTestCase(APITestCase):
    def setUp(self):
        self.researcher = G(
            User, is_active=True, is_researcher=True, given_name="Researcher 1"
        )
        self.participant = G(User, is_active=True, given_name="Participant 1")
        self.superuser = G(User, is_active=True, is_researcher=True, is_superuser=True)
        self.demographics = G(DemographicData, user=self.participant)
        self.participant.save()

        self.child = G(Child, user=self.participant, given_name="Sally")
        self.child_of_researcher = G(Child, user=self.researcher, given_name="Grace")

        self.lab = G(Lab, name="MIT")
        self.study = G(
            Study,
            creator=self.researcher,
            lab=self.lab,
            study_type=StudyType.get_ember_frame_player(),
        )
        self.response = G(Response, child=self.child, study=self.study, completed=False)
        self.consented_response = G(
            Response,
            child=self.child,
            study=self.study,
            completed=False,
            completed_consent_frame=True,
        )
        self.positive_consent_ruling = G(
            ConsentRuling, response=self.consented_response, action="accepted"
        )
        self.url = reverse("api:response-list", kwargs={"version": "v1"})
        self.response_detail_url = f"{self.url}{self.response.uuid}/"
        self.consented_response_detail_url = (
            f"{self.url}{self.consented_response.uuid}/"
        )
        self.client = APIClient()

        self.data = {
            "data": {
                "attributes": {
                    "global_event_timings": [],
                    "exp_data": {"first_frame": {}, "second_frame": {}},
                    "sequence": [],
                    "completed": False,
                    "completed_consent_frame": False,
                },
                "relationships": {
                    "child": {"data": {"type": "children", "id": str(self.child.uuid)}},
                    "study": {"data": {"type": "studies", "id": str(self.study.uuid)}},
                },
                "type": "responses",
            }
        }
        self.patch_data = {
            "data": {
                "attributes": {
                    "global_event_timings": [],
                    "exp_data": {"first_frame": {}, "second_frame": {}},
                    "sequence": ["first_frame", "second_frame"],
                    "completed": True,
                    "completed_consent_frame": True,
                },
                "type": "responses",
                "id": str(self.response.uuid),
            }
        }

        # for testing response API with jsPsych studies
        self.study_jspsych = G(
            Study,
            creator=self.researcher,
            lab=self.lab,
            study_type=StudyType.get_jspsych(),
        )

    # Response List test
    def testGetResponseListUnauthenticated(self):
        #  Must be authenticated to view participants
        api_response = self.client.get(
            self.url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_401_UNAUTHORIZED)

    def testGetResponseOrderingReverseDateModified(self):
        assign_perm(
            StudyPermission.READ_STUDY_RESPONSE_DATA.prefixed_codename,
            self.researcher,
            self.study,
        )
        self.client.force_authenticate(user=self.researcher)
        self.response2 = G(
            Response,
            child=self.child,
            study=self.study,
            completed=False,
            completed_consent_frame=True,
        )
        self.positive_consent_ruling2 = G(
            ConsentRuling, response=self.response2, action="accepted"
        )
        self.response3 = G(
            Response,
            child=self.child,
            study=self.study,
            completed=False,
            completed_consent_frame=True,
        )
        self.positive_consent_ruling3 = G(
            ConsentRuling, response=self.response3, action="accepted"
        )
        api_response = self.client.get(
            self.url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(api_response.data["links"]["meta"]["count"], 3)
        self.assertIn(str(self.response3.uuid), api_response.data["results"][0]["url"])
        self.assertIn(str(self.response2.uuid), api_response.data["results"][1]["url"])
        self.assertIn(
            str(self.consented_response.uuid), api_response.data["results"][2]["url"]
        )

    def testGetResponsesListByOwnChildren(self):
        # Participant can view their own responses
        self.client.force_authenticate(user=self.participant)
        api_response = self.client.get(
            self.url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)

        # Should get both the consented and unconsented.
        self.assertEqual(api_response.data["links"]["meta"]["count"], 2)

    def testGetResponsesListViewStudyPermissions(self):
        # Can view study permissions insufficient to view responses
        assign_perm(
            StudyPermission.READ_STUDY_DETAILS.prefixed_codename,
            self.researcher,
            self.study,
        )
        assign_perm(
            StudyPermission.WRITE_STUDY_DETAILS.prefixed_codename,
            self.researcher,
            self.study,
        )
        self.lab.admin_group.user_set.add(self.researcher)
        self.lab.save()
        self.client.force_authenticate(user=self.researcher)
        api_response = self.client.get(
            self.url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(api_response.data["links"]["meta"]["count"], 0)

    def testGetResponsesListViewStudyResponsesPermissions(self):
        # With can_view_study_responses permissions, can view study responses
        assign_perm(
            StudyPermission.READ_STUDY_RESPONSE_DATA.prefixed_codename,
            self.researcher,
            self.study,
        )
        self.client.force_authenticate(user=self.researcher)
        api_response = self.client.get(
            self.url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(api_response.data["links"]["meta"]["count"], 1)

    def testGetResponsesListLabwideViewStudyResponsesPermissions(self):
        assign_perm(
            LabPermission.READ_STUDY_RESPONSE_DATA.prefixed_codename,
            self.researcher,
            self.study.lab,
        )
        self.client.force_authenticate(user=self.researcher)
        api_response = self.client.get(
            self.url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(api_response.data["links"]["meta"]["count"], 1)

    # Response Detail tests
    def testGetResponseDetailUnauthenticated(self):
        # Can't view response detail unless authenticated
        api_response = self.client.get(
            self.consented_response_detail_url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_401_UNAUTHORIZED)

    def testGetResponseDetailByOwnChildren(self):
        # Participant can view their own response detail regardless of consent coding
        self.client.force_authenticate(user=self.participant)
        api_response = self.client.get(
            self.response_detail_url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)

    def testGetResponseDetailViewStudyPermissions(self):
        # Can view study permissions insufficient to view responses
        assign_perm(
            StudyPermission.READ_STUDY_DETAILS.prefixed_codename,
            self.researcher,
            self.study,
        )
        assign_perm(
            StudyPermission.WRITE_STUDY_DETAILS.prefixed_codename,
            self.researcher,
            self.study,
        )
        self.lab.admin_group.user_set.add(self.researcher)
        self.lab.save()
        self.client.force_authenticate(user=self.researcher)
        api_response = self.client.get(
            self.consented_response_detail_url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_404_NOT_FOUND)

    def testGetResponseDetailViewStudyResponsesPermissions(self):
        # With can_view_study_responses permissions, can view study response detail,
        # but still can't view non-consented response
        assign_perm(
            StudyPermission.READ_STUDY_RESPONSE_DATA.prefixed_codename,
            self.researcher,
            self.study,
        )
        self.client.force_authenticate(user=self.researcher)
        api_response = self.client.get(
            self.response_detail_url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_404_NOT_FOUND)

    def testGetResponseDetailViewStudyResponsesPermissionsAfterConsent(self):
        # With can_view_study_responses permissions, can view study response detail
        assign_perm(
            StudyPermission.READ_STUDY_RESPONSE_DATA.prefixed_codename,
            self.researcher,
            self.study,
        )
        self.client.force_authenticate(user=self.researcher)

        api_response = self.client.get(
            self.consented_response_detail_url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(api_response.data["completed"], False)
        self.assertEqual(api_response.data["completed_consent_frame"], True)

    def testGetResponseDetailLabwideViewStudyResponsesPermissionsAfterConsent(self):
        # With can_view_study_responses permissions, can view study response detail
        assign_perm(
            LabPermission.READ_STUDY_RESPONSE_DATA.prefixed_codename,
            self.researcher,
            self.study.lab,
        )
        self.client.force_authenticate(user=self.researcher)

        api_response = self.client.get(
            self.consented_response_detail_url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(api_response.data["completed"], False)
        self.assertEqual(api_response.data["completed_consent_frame"], True)

    # POST Responses tests
    def testPostResponse(self):
        self.client.force_authenticate(user=self.participant)
        api_response = self.client.post(
            self.url, json.dumps(self.data), content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(api_response.data["completed"], False)
        self.assertEqual(Response.objects.count(), 3)

    def testPostResponseWithNotYourChild(self):
        self.client.force_authenticate(user=self.participant)
        self.data["data"]["relationships"]["child"]["data"]["id"] = str(
            self.child_of_researcher.uuid
        )
        api_response = self.client.post(
            self.url, json.dumps(self.data), content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_403_FORBIDDEN)

    def post_response_from(self, ip):
        """Create a response as the participant, from `ip`, with a block rule for
        BLOCKED_IP in effect.
        """
        # Rolling back a test's rules doesn't clear the cache.
        BlockRule.clear_cache()
        self.addCleanup(BlockRule.clear_cache)
        # Instead of the GeoIP databases.
        self.enterContext(patch("web.geoip.country", return_value=None))
        self.enterContext(patch("web.geoip.asn", return_value=None))
        self.rule = BlockRule.objects.create(value=BLOCKED_IP)
        self.client.force_authenticate(user=self.participant)
        return self.client.post(
            self.url,
            json.dumps(self.data),
            content_type="application/vnd.api+json",
            HTTP_X_REAL_IP=ip,
        )

    def testPostResponseBlocked(self):
        with self.assertLogs("web.middleware", level="INFO") as logs:
            api_response = self.post_response_from(BLOCKED_IP)
        self.assertEqual(api_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(Response.objects.count(), 2)
        self.assertIn(f"stopped user {self.participant.pk}", logs.output[0])
        self.assertTrue(
            ParticipationBlockRecord.objects.filter(
                user=self.participant, rule=self.rule
            ).exists()
        )

    def testPostResponseFromOtherIpNotBlocked(self):
        api_response = self.post_response_from(OTHER_IP)
        self.assertEqual(api_response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Response.objects.count(), 3)

    @override_settings(BLOCK_RULES_REPORT_ONLY=True)
    def testPostResponseBlockedReportOnly(self):
        with self.assertLogs("web.middleware", level="INFO") as logs:
            api_response = self.post_response_from(BLOCKED_IP)
        self.assertEqual(api_response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Response.objects.count(), 3)
        self.assertIn("would have stopped (report only)", logs.output[0])

    def testPostResponseNeedDataHeader(self):
        self.client.force_authenticate(user=self.participant)
        data = {}
        api_response = self.client.post(
            self.url, json.dumps(data), content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(api_response.data[0]["detail"].code, "parse_error")
        self.assertEqual(api_response.data[0]["source"]["pointer"], "/data")

    def testPostResponseNeedResponsesType(self):
        self.client.force_authenticate(user=self.participant)
        self.data["data"]["type"] = "bad"
        api_response = self.client.post(
            self.url, json.dumps(self.data), content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_409_CONFLICT)

    def testPostResponseNeedChildRelationship(self):
        self.client.force_authenticate(user=self.participant)
        self.data["data"]["relationships"] = {
            "study": {"data": {"type": "studies", "id": str(self.study.uuid)}}
        }
        api_response = self.client.post(
            self.url, json.dumps(self.data), content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(api_response.data[0]["detail"].code, "required")
        self.assertEqual(
            api_response.data[0]["source"]["pointer"], "/data/relationships/child"
        )

    def testPostResponseNeedStudyRelationship(self):
        self.client.force_authenticate(user=self.participant)
        self.data["data"]["relationships"] = {
            "child": {"data": {"type": "children", "id": str(self.child.uuid)}}
        }
        api_response = self.client.post(
            self.url, json.dumps(self.data), content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(api_response.data[0]["detail"].code, "required")
        self.assertEqual(
            api_response.data[0]["source"]["pointer"], "/data/relationships/study"
        )

    def testPostResponseWithEmptyAttributes(self):
        self.client.force_authenticate(user=self.participant)
        self.data["data"]["attributes"] = {}
        api_response = self.client.post(
            self.url, json.dumps(self.data), content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_201_CREATED)

    # PATCH responses
    def testPatchResponseAttributes(self):
        self.client.force_authenticate(user=self.participant)
        api_response = self.client.patch(
            self.response_detail_url,
            json.dumps(self.patch_data),
            content_type="application/vnd.api+json",
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(api_response.data["sequence"], ["first_frame", "second_frame"])

    def testPatchResponseAttributesTopLevelKeysUnderscoredOnly(self):
        self.client.force_authenticate(user=self.participant)

        data = {
            "data": {
                "id": str(self.response.uuid),
                "attributes": {
                    "conditions": {
                        "8-pref-phys-videos": {
                            "startType": 5,
                            "showStay": 8,
                            "whichObjects": [8, 5, 6, 8],
                        }
                    },
                    "global_event_timings": [],
                    "exp_data": {
                        "0-0-video-config": {
                            "eventTimings": [
                                {
                                    "eventType": "nextFrame",
                                    "timestamp": "2017-10-31T20:09:47.479Z",
                                }
                            ]
                        },
                        "1-1-video-consent": {
                            "videoId": "e729321f-418f-4728-992c-9364623dbe9b_1-video-consent_bdebd15b-adc7-4377-b2f6-e9f3de70dd19",
                            "eventTimings": [
                                {
                                    "eventType": "hasCamAccess",
                                    "timestamp": "2017-10-31T20:09:48.096Z",
                                    "hasCamAccess": "True",
                                    "videoId": "e729321f-418f-4728-992c-9364623dbe9b_1-video-consent_bdebd15b-adc7-4377-b2f6-e9f3de70dd19",
                                    "streamTime": "None",
                                },
                                {
                                    "eventType": "videoStreamConnection",
                                    "timestamp": "2017-10-31T20:09:50.534Z",
                                    "status": "NetConnection.Connect.Success",
                                    "videoId": "e729321f-418f-4728-992c-9364623dbe9b_1-video-consent_bdebd15b-adc7-4377-b2f6-e9f3de70dd19",
                                    "streamTime": "None",
                                },
                                {
                                    "eventType": "stoppingCapture",
                                    "timestamp": "2017-10-31T20:09:53.051Z",
                                    "videoId": "e729321f-418f-4728-992c-9364623dbe9b_1-video-consent_bdebd15b-adc7-4377-b2f6-e9f3de70dd19",
                                    "streamTime": 2.459,
                                },
                                {
                                    "eventType": "nextFrame",
                                    "timestamp": "2017-10-31T20:09:53.651Z",
                                    "videoId": "e729321f-418f-4728-992c-9364623dbe9b_1-video-consent_bdebd15b-adc7-4377-b2f6-e9f3de70dd19",
                                    "streamTime": "None",
                                },
                            ],
                        },
                        "2-2-instructions": {
                            "confirmationCode": "6YdLL",
                            "eventTimings": [
                                {
                                    "eventType": "nextFrame",
                                    "timestamp": "2017-10-31T20:09:56.472Z",
                                }
                            ],
                        },
                        "5-5-mood-survey": {
                            "rested": "1",
                            "healthy": "1",
                            "childHappy": "1",
                            "active": "1",
                            "energetic": "1",
                            "ontopofstuff": "1",
                            "parentHappy": "1",
                            "napWakeUp": "11:00",
                            "usualNapSchedule": "no",
                            "lastEat": "6:00",
                            "doingBefore": "s",
                            "eventTimings": [
                                {
                                    "eventType": "nextFrame",
                                    "timestamp": "2017-10-31T20:10:17.269Z",
                                }
                            ],
                        },
                    },
                    "sequence": [
                        "0-0-video-config",
                        "1-1-video-consent",
                        "2-2-instructions",
                        "5-5-mood-survey",
                    ],
                    "completed": "False",
                    "completed_consent_frame": "true",
                },
                "type": "responses",
            }
        }

        api_response = self.client.patch(
            self.response_detail_url,
            json.dumps(data),
            content_type="application/vnd.api+json",
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            api_response.data["sequence"],
            [
                "0-0-video-config",
                "1-1-video-consent",
                "2-2-instructions",
                "5-5-mood-survey",
            ],
        )
        self.assertEqual(
            api_response.data["exp_data"]["0-0-video-config"],
            {
                "eventTimings": [
                    {"eventType": "nextFrame", "timestamp": "2017-10-31T20:09:47.479Z"}
                ]
            },
        )
        self.assertEqual(
            api_response.data["exp_data"]["5-5-mood-survey"],
            {
                "rested": "1",
                "healthy": "1",
                "childHappy": "1",
                "active": "1",
                "energetic": "1",
                "ontopofstuff": "1",
                "parentHappy": "1",
                "napWakeUp": "11:00",
                "usualNapSchedule": "no",
                "lastEat": "6:00",
                "doingBefore": "s",
                "eventTimings": [
                    {"eventType": "nextFrame", "timestamp": "2017-10-31T20:10:17.269Z"}
                ],
            },
        )

    # Test sequence values for jsPsych response patches.
    # Unlike EFP, the response sequence is created server-side for jsPsych responses.
    def testPatchJsPsychResponseNoData(self):
        # If exp data is missing and there is no data saved yet, the sequence should be empty
        self.client.force_authenticate(user=self.participant)
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            completed=False,
        )
        patch_url = f"{self.url}{response.uuid}/"
        data = {
            "data": {  # no exp_data
                "relationships": {
                    "child": {"data": {"type": "children", "id": str(self.child.uuid)}},
                    "study": {
                        "data": {"type": "studies", "id": str(self.study_jspsych.uuid)}
                    },
                },
                "type": "responses",
                "id": str(response.uuid),
            }
        }
        api_response = self.client.patch(
            patch_url,
            json.dumps(data),
            content_type="application/vnd.api+json",
        )
        self.assertEqual(
            api_response.status_code, status.HTTP_200_OK, msg=api_response.data
        )
        self.assertEqual(api_response.data["sequence"], [])

    def testPatchJsPsychResponseWithData(self):
        # If exp_data is valid, the sequence should be created from the updated data.
        self.client.force_authenticate(user=self.participant)
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            completed=False,
        )
        patch_url = f"{self.url}{response.uuid}/"
        data = {
            "data": {
                "attributes": {
                    "exp_data": [
                        {"trial_index": 10, "trial_type": "video-config"},
                        {"trial_index": 11, "trial_type": "video-consent"},
                    ]
                },
                "relationships": {
                    "child": {"data": {"type": "children", "id": str(self.child.uuid)}},
                    "study": {
                        "data": {"type": "studies", "id": str(self.study_jspsych.uuid)}
                    },
                },
                "type": "responses",
                "id": str(response.uuid),
            }
        }
        api_response = self.client.patch(
            patch_url,
            json.dumps(data),
            content_type="application/vnd.api+json",
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            api_response.data["sequence"], ["10-video-config", "11-video-consent"]
        )

    def testPatchJsPsychResponseSequenceIsIgnored(self):
        # If the patch request sends a sequence value, it should be ignored
        self.client.force_authenticate(user=self.participant)
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            completed=False,
        )
        patch_url = f"{self.url}{response.uuid}/"
        data = {
            "data": {
                "attributes": {
                    "exp_data": [
                        {"trial_index": 20, "trial_type": "video-config"},
                        {"trial_index": 21, "trial_type": "video-consent"},
                    ],
                    "sequence": ["this", "should", "be", "ignored"],
                },
                "relationships": {
                    "child": {"data": {"type": "children", "id": str(self.child.uuid)}},
                    "study": {
                        "data": {"type": "studies", "id": str(self.study_jspsych.uuid)}
                    },
                },
                "type": "responses",
                "id": str(response.uuid),
            }
        }
        api_response = self.client.patch(
            patch_url,
            json.dumps(data),
            content_type="application/vnd.api+json",
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            api_response.data["sequence"], ["20-video-config", "21-video-consent"]
        )

    def testPatchJsPsychResponseKeepsExistingExpDataValueIfMissing(self):
        # If patch request does not contain exp_data, then any existing exp_data/sequence for this object should be kept.
        self.client.force_authenticate(user=self.participant)
        existing_exp_data = [
            {"trial_index": 40, "trial_type": "video-config"},
            {"trial_index": 41, "trial_type": "video-consent"},
        ]
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            exp_data=existing_exp_data,
            sequence=["40-video-config", "41-video-consent"],
            completed=False,
        )
        patch_url = f"{self.url}{response.uuid}/"
        data = {
            "data": {
                "relationships": {
                    "child": {"data": {"type": "children", "id": str(self.child.uuid)}},
                    "study": {
                        "data": {"type": "studies", "id": str(self.study_jspsych.uuid)}
                    },
                },
                "type": "responses",
                "id": str(response.uuid),
            }
        }
        api_response = self.client.patch(
            patch_url,
            json.dumps(data),
            content_type="application/vnd.api+json",
        )
        self.assertEqual(api_response.status_code, status.HTTP_200_OK)
        self.assertEqual(api_response.data["exp_data"], existing_exp_data)
        self.assertEqual(
            api_response.data["sequence"], ["40-video-config", "41-video-consent"]
        )

    # Delete responses
    def testDeleteResponse(self):
        self.client.force_authenticate(user=self.superuser)
        api_response = self.client.delete(
            self.response_detail_url, content_type="application/vnd.api+json"
        )
        self.assertEqual(api_response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    # Response writeable serializer - PATCH/update jsPsych response objects (does not apply to EFP)
    def testResponseWriteableSerializerComputesJsPsychSequence(self):
        # If exp data is formatted correctly, the serializer will generate the sequence array from the data
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            completed=False,
        )
        exp_data = [
            {"trial_index": 7, "trial_type": "video-config"},
            {"trial_index": 8, "trial_type": "video-consent"},
        ]
        serializer = ResponseWriteableSerializer(
            instance=response,
            data={"exp_data": exp_data},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        self.assertEqual(updated.sequence, ["7-video-config", "8-video-consent"])

    def testResponseWriteableSerializerJsPsychDataIsMissing(self):
        # If exp data is missing and there is no existing exp_data for this response object, the sequence should be an empty array
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            completed=False,
        )
        serializer = ResponseWriteableSerializer(
            instance=response,
            data={},  # no exp_data
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        self.assertEqual(updated.sequence, [])

    def testResponseWriteableSerializerJsPsychDataWrongType(self):
        # If exp data is the wrong type (not a list), the update should fail
        response = G(
            Response, child=self.child, study=self.study_jspsych, completed=False
        )
        serializer = ResponseWriteableSerializer(
            instance=response,
            data={"exp_data": 42},
            partial=True,
        )
        with self.assertLogs("studies.serializers", level="WARNING"):
            self.assertFalse(serializer.is_valid())
        self.assertIn("exp_data", serializer.errors)
        self.assertIn(
            "jsPsych exp_data must be a list, instead received int",
            str(serializer.errors["exp_data"]),
        )

    def testResponseWriteableSerializerJsPsychDataElementsNotDicts(self):
        # If an element in the exp_data list is not a dict, the sequence should skip it
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            completed=False,
        )
        exp_data = [
            {"trial_index": 1, "trial_type": "html-button-response"},
            "not-a-dict",
            {"trial_index": 2, "trial_type": "instructions"},
        ]
        serializer = ResponseWriteableSerializer(
            instance=response,
            data={"exp_data": exp_data},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        self.assertEqual(updated.sequence, ["1-html-button-response", "2-instructions"])

    def testResponseWriteableSerializerJsPsychDataMissingKeys(self):
        # If a required key is missing from a trial object, the sequence should skip it
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            completed=False,
        )
        exp_data = [
            {"trial_index": 1},  # missing trial_type
            {"trial_index": 2, "trial_type": "video-consent"},
            {"trial_type": "html-button-response"},  # missing trial_index
        ]
        serializer = ResponseWriteableSerializer(
            instance=response,
            data={"exp_data": exp_data},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        self.assertEqual(updated.sequence, ["2-video-consent"])

    def testResponseWriteableSerializerKeepsExistingJsPsychExpDataIfMissing(self):
        # If exp_data is missing from the validated data that the serializer receives, then any existing exp_data and sequence values should remain untouched.
        existing_exp_data = [
            {"trial_index": 0, "trial_type": "html-button-response"},
            {"trial_index": 1, "trial_type": "start-recording"},
        ]
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            exp_data=existing_exp_data,
            sequence=["0-html-button-response", "1-start-recording"],
            completed=False,
        )
        serializer = ResponseWriteableSerializer(
            instance=response,
            data={},
            partial=True,
        )
        # Valid because no fields are being updated/validated
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        self.assertEqual(updated.exp_data, existing_exp_data)
        self.assertEqual(
            updated.sequence, ["0-html-button-response", "1-start-recording"]
        )

    def testResponseWriteableSerializerKeepsExistingJsPsychExpDataIfNone(self):
        # If exp_data is explicitly set to None when there is existing data, then validation should fail and existing data should not be overwritten.
        existing_exp_data = [
            {"trial_index": 0, "trial_type": "html-button-response"},
            {"trial_index": 1, "trial_type": "start-recording"},
        ]
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            exp_data=existing_exp_data,
            sequence=["0-html-button-response", "1-start-recording"],
            completed=False,
        )
        serializer = ResponseWriteableSerializer(
            instance=response,
            data={"exp_data": None},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("exp_data", serializer.errors)
        self.assertIn("This field may not be null.", str(serializer.errors["exp_data"]))

    def testResponseWriteableSerializerRejectsShorterJsPsychExpData(self):
        # If new exp_data is shorter than existing exp_data, validation should fail
        existing_exp_data = [
            {"trial_index": 0, "trial_type": "video-config"},
            {"trial_index": 1, "trial_type": "video-consent"},
            {"trial_index": 2, "trial_type": "instructions"},
        ]  # 3 trials
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            exp_data=existing_exp_data,
            completed=False,
        )
        new_exp_data_1 = [
            {"trial_index": 0, "trial_type": "video-config"},
        ]  # 1 trials
        new_exp_data_2 = [
            {"trial_index": 0, "trial_type": "video-config"},
            {"trial_index": 1, "trial_type": "video-consent"},
        ]  # 2 trials
        serializer_1 = ResponseWriteableSerializer(
            instance=response,
            data={"exp_data": new_exp_data_1},
            partial=True,
        )
        with self.assertLogs("studies.serializers", level="WARNING"):
            self.assertFalse(serializer_1.is_valid())
        self.assertIn("exp_data", serializer_1.errors)
        self.assertIn(
            "Rejected jsPsych PATCH update: exp_data cannot reduce in length",
            str(serializer_1.errors["exp_data"]),
        )
        serializer_2 = ResponseWriteableSerializer(
            instance=response,
            data={"exp_data": new_exp_data_2},
            partial=True,
        )
        with self.assertLogs("studies.serializers", level="WARNING"):
            self.assertFalse(serializer_2.is_valid())
        self.assertIn("exp_data", serializer_2.errors)
        self.assertIn(
            "Rejected jsPsych PATCH update: exp_data cannot reduce in length",
            str(serializer_2.errors["exp_data"]),
        )

    def testResponseWriteableSerializerAcceptsEqualLengthJsPsychExpData(self):
        # If new exp_data has the same number of elements, it should be accepted (modifications allowed)
        existing_exp_data = [
            {"trial_index": 0, "trial_type": "video-config"},
            {"trial_index": 1, "trial_type": "video-consent"},
        ]
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            exp_data=existing_exp_data,
            completed=False,
        )
        equal_length_exp_data = [
            {"trial_index": 3, "trial_type": "different-video-config"},
            {
                "trial_index": 4,
                "trial_type": "different-video-consent",
                "another_key": "another_value",
            },
        ]
        serializer = ResponseWriteableSerializer(
            instance=response,
            data={"exp_data": equal_length_exp_data},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        updated = serializer.save()
        self.assertEqual(
            updated.sequence, ["3-different-video-config", "4-different-video-consent"]
        )

    def testResponseWriteableSerializerAcceptsLongerJsPsychExpData(self):
        # If new exp_data is longer, it should be accepted and sequence should be updated
        existing_exp_data = [
            {"trial_index": 0, "trial_type": "video-config"},
        ]
        response = G(
            Response,
            child=self.child,
            study=self.study_jspsych,
            study_type=self.study_jspsych.study_type,
            exp_data=existing_exp_data,
            completed=False,
        )
        longer_exp_data = [
            {"trial_index": 0, "trial_type": "video-config"},
            {"trial_index": 1, "trial_type": "video-consent"},
        ]
        serializer_1 = ResponseWriteableSerializer(
            instance=response,
            data={"exp_data": longer_exp_data},
            partial=True,
        )
        self.assertTrue(serializer_1.is_valid(), serializer_1.errors)
        updated_1 = serializer_1.save()
        self.assertEqual(updated_1.sequence, ["0-video-config", "1-video-consent"])
        much_longer_exp_data = [
            {"trial_index": 0, "trial_type": "video-config"},
            {"trial_index": 1, "trial_type": "video-consent"},
            {"trial_index": 2, "trial_type": "trial"},
            {"trial_index": 3, "trial_type": "trial"},
            {"trial_index": 4, "trial_type": "trial"},
            {"trial_index": 5, "trial_type": "trial"},
        ]
        serializer_2 = ResponseWriteableSerializer(
            instance=response,
            data={"exp_data": much_longer_exp_data},
            partial=True,
        )
        self.assertTrue(serializer_2.is_valid(), serializer_2.errors)
        updated_2 = serializer_2.save()
        self.assertEqual(
            updated_2.sequence,
            [
                "0-video-config",
                "1-video-consent",
                "2-trial",
                "3-trial",
                "4-trial",
                "5-trial",
            ],
        )
