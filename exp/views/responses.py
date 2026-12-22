import csv
import datetime
import io
import json
import logging
import os
import tempfile
import zipfile
from functools import cached_property
from typing import Dict, KeysView, List, NamedTuple, Set, Text, Union

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import UserPassesTestMixin
from django.core.exceptions import (
    ObjectDoesNotExist,
    SuspiciousOperation,
    ValidationError,
)
from django.core.paginator import Paginator
from django.db.models import Prefetch
from django.http import (
    FileResponse,
    HttpResponse,
    HttpResponseRedirect,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import redirect, reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views import generic
from django.views.generic.base import View
from django.views.generic.detail import SingleObjectMixin
from django.views.generic.list import MultipleObjectMixin

from accounting import points_gate
from accounts.utils import hash_child_id, hash_id, hash_participant_id
from exp.utils import (
    RESPONSE_PAGE_SIZE,
    csv_dict_output_and_writer,
    csv_namedtuple_writer,
    flatten_dict,
    study_name_for_files,
)
from exp.views.mixins import (
    CanViewStudyResponsesMixin,
    ResearcherLoginRequiredMixin,
    SingleObjectFetchProtocol,
    StudyLookupMixin,
)
from exp.views.responses_data import DEMOGRAPHIC_COLUMNS, RESPONSE_COLUMNS
from studies.helpers import ResponseEligibility, get_absolute_url
from studies.models import REJECTED, Feedback, Response, Study, Video
from studies.permissions import StudyPermission
from studies.queries import (
    get_consent_statistics,
    get_response_type_counts,
    get_response_type_counts_external,
    get_responses_with_current_rulings_and_videos,
    get_summary_statistics_external,
    get_unsettled_pending_consent_tallied,
)
from studies.settlement import (
    can_settle,
    expected_settlement_time,
)
from studies.tasks import build_framedata_dict, build_zipfile_of_videos

logger = logging.getLogger(__name__)

CONTENT_TYPE = "text/csv"

# Which headers from the response data summary should go in the child data downloads
CHILD_CSV_HEADERS = [
    col.id
    for col in RESPONSE_COLUMNS
    if col.id.startswith("child__") or col.id.startswith("participant__")
]

IDENTIFIABLE_DATA_HEADERS = {col.id for col in RESPONSE_COLUMNS if col.identifiable}


def csv_filename(study: Study, *args) -> Text:
    """Generate CSV filename.

    Args:
        study (Study): Study model object

    Returns:
        Text: CSV filename
    """
    args = map(str, args)
    return f"{study_name_for_files(study.name)}_{'_'.join(args)}.csv"


def keyword_filename(keywords: object, filetype: str) -> Text:
    """Generates filename for CSV using keyword key-value pairs.

    Args:
        keywords (object): Dict with key-value pairs respresenting keywords
        filetype (str): string indication file extension

    Returns:
        Text: CSV filename with keyword formatting
    """
    return_str = "_".join([f"{key}-{value}" for key, value in keywords.items()])
    return f"{return_str}_data.{filetype}"


def set_content_disposition(response: HttpResponse, filename: Text) -> None:
    """Set filename in response

    Args:
        response (HttpResponse): Respose object return from view
        filename (Text): The file's name
    """
    response["Content-Disposition"] = 'attachment; filename="{}"'.format(filename)


def study_responses_all(study: Study) -> HttpResponse:
    return redirect(reverse("exp:study-responses-all", kwargs={"pk": study.id}))


def get_response_headers(
    selected_header_ids: Union[Set, List],
    all_available_header_ids: Union[Set, KeysView],
) -> List:
    """Get ordered list of response headers for download.

    Select and order the appropriate headers to include in a file download, based on
    which optional headers are selected and which headers are available.

    Args:
        selected_header_ids: which optional headers to include (corresponding to id values in
            RESPONSE_COLUMNS). Headers that are specified as optional in RESPONSE_COLUMNS will
            only be included if listed in selected_header_ids.

        all_available_header_ids: all header ids we have data for. Any header ids that are in
            this set but not in RESPONSE_COLUMNS will be added to the end of the output list.

    Returns:
        List of headers to include, consisting of the following in order:
        1) Headers in RESPONSE_COLUMNS, in order, omitting any that are optional and were not selected
        2) Extra headers from all_available_header_ids not included in (1), in alpha order
    """
    unselected_optional_ids = {
        col.id
        for col in RESPONSE_COLUMNS
        if col.optional and col.id not in selected_header_ids
    }
    selected_standard_header_ids = [
        col.id
        for col in RESPONSE_COLUMNS[0:-3]
        if col.id not in unselected_optional_ids
    ]
    return selected_standard_header_ids + sorted(
        list(
            all_available_header_ids
            - set(selected_standard_header_ids)
            - unselected_optional_ids
        )
    )


def get_demographic_headers(selected_header_ids=None) -> List[str]:
    """Get ordered list of demographic headers for download.

    Args:
        selected_header_ids(set or list): which optional headers to include (corresponding
            to id values in DEMOGRAPHIC_COLUMNS).

    Returns:
        Ordered list of headers to include in download

        Headers are id values from DEMOGRAPHIC_COLUMNS in order, omitting any that are optional
        and were not included in selected_header_ids.
    """
    if selected_header_ids is None:
        selected_header_ids = {}
    return [
        col.id
        for col in DEMOGRAPHIC_COLUMNS
        if col.id in selected_header_ids or not col.optional
    ]


def construct_response_dictionary(
    resp, columns, optional_headers, include_exp_data=True
):
    if optional_headers is None:
        optional_headers = {}
    resp_dict = {}
    for col in columns:
        if col.id in optional_headers or not col.optional:
            try:
                object_name, field_name = col.id.split("__")
                if object_name in resp_dict:
                    resp_dict[object_name][field_name] = col.extractor(resp)
                else:
                    resp_dict[object_name] = {field_name: col.extractor(resp)}
            except ValueError:
                resp_dict[col.id] = col.extractor(resp)
    # Include exp_data field in dictionary?
    if include_exp_data:
        resp_dict["exp_data"] = resp.exp_data
    return resp_dict


class FrameDataRow(NamedTuple):
    response_uuid: str
    child_hashed_id: str
    frame_id: str
    event_number: str
    key: str
    value: str


FRAME_DATA_HEADER_DESCRIPTIONS = {
    "response_uuid": "Unique identifier for this response; can be matched to summary data and video filenames",
    "child_hashed_id": (
        "Hashed identifier for the child associated with this response; can be matched to summary data "
        "child_hashed_id. This random ID may be published directly; it is specific to this study. If you "
        "need to match children across multiple studies, use the child_global_id."
    ),
    "frame_id": (
        "Identifier for the particular frame responsible for this data; matches up to an element in the "
        "response_sequence in the summary data file"
    ),
    "event_number": (
        "Index of the event responsible for this data, if this is an event. Indexes start from 0 within each "
        "frame (and within global data) within each response. Blank for non-event data."
    ),
    "key": "Label for a piece of data collected during this frame - for example, 'formData.child_favorite_animal'",
    "value": "Value of the data associated with this key (of the indexed event if applicable) - for example, 'giraffe'",
}


def get_frame_data(resp: Union[Response, Dict]) -> List[FrameDataRow]:
    """Get list of data stored in response's exp_data and global_event_timings fields.

    Args:
        resp(Response or dict): response data to process. If dict, must contain fields
            child__uuid, study__uuid, study__salt, study__hash_digits, uuid, exp_data, and
            global_event_timings.

    Returns:
        List of FrameDataRows each representing a single piece of data from global_event_timings or
        exp_data. Descriptions of each field of the FrameDataRow are given in FRAME_DATA_HEADER_DESCRIPTIONS.
    """

    if isinstance(resp, Response):
        resp = {
            "child__uuid": resp.child.uuid,
            "study__uuid": resp.study.uuid,
            "study__salt": resp.study.salt,
            "study__hash_digits": resp.study.hash_digits,
            "uuid": resp.uuid,
            "exp_data": resp.normalized_exp_data,
            "global_event_timings": resp.global_event_timings,
        }

    frame_data_tuples = []
    child_hashed_id = hash_id(
        resp["child__uuid"],
        resp["study__uuid"],
        resp["study__salt"],
        resp["study__hash_digits"],
    )

    # First add all of the global event timings as events with frame_id "global"
    for i_event, event in enumerate(resp["global_event_timings"]):
        for key, value in event.items():
            frame_data_tuples.append(
                FrameDataRow(
                    child_hashed_id=child_hashed_id,
                    response_uuid=str(resp["uuid"]),
                    frame_id="global",
                    key=key,
                    event_number=str(i_event),
                    value=value,
                )
            )

    # Next add all data in exp_data
    event_prefix = "eventTimings."
    for frame_id, frame_data in resp["exp_data"].items():
        if not isinstance(frame_data, dict):
            frame_data_tuples.append(
                FrameDataRow(
                    child_hashed_id=child_hashed_id,
                    response_uuid=str(resp["uuid"]),
                    frame_id=frame_id,
                    key="",
                    event_number="",
                    value=frame_data,
                )
            )
            continue
        for key, value in flatten_dict(frame_data).items():
            # Process event data separately and include event_number within frame
            if key.startswith(event_prefix):
                key_pieces = key.split(".")
                frame_data_tuples.append(
                    FrameDataRow(
                        child_hashed_id=child_hashed_id,
                        response_uuid=str(resp["uuid"]),
                        frame_id=frame_id,
                        key=".".join(key_pieces[2:]),
                        event_number=str(key_pieces[1]),
                        value=value,
                    )
                )
                # omit frameType values from CSV
            elif key == "frameType":
                continue
                # Omit the DOB from any exit survey
            elif key == "birthDate" and frame_data.get("frameType", None) == "EXIT":
                continue
                # Omit empty generatedProperties values from CSV
            elif key == "generatedProperties" and not value:
                continue
                # For all other data, create a regular entry with frame_id and no event #
            else:
                frame_data_tuples.append(
                    FrameDataRow(
                        child_hashed_id=child_hashed_id,
                        response_uuid=str(resp["uuid"]),
                        frame_id=frame_id,
                        key=key,
                        event_number="",
                        value=value,
                    )
                )

    return frame_data_tuples


"""Get headers and rows for constructing csv for response overview download

    Args:
        paginator(Paginator): Serialized set of entries from the studies_responses table
        study(Study): Query object for the given study

    Returns:
        session_list(list of strings): list of assembled rows for response csv
        header_options(list of strings): list of selected headers from header_options
        header_list(list of strings): comprehensive list of headers
    """


def get_study_responses_csv(self, paginator, study):
    headers = set()
    session_list = []

    for page_num in paginator.page_range:
        page_of_responses = paginator.page(page_num)
        for resp in page_of_responses:
            row_data = flatten_dict(
                {col.id: col.extractor(resp) for col in RESPONSE_COLUMNS}
            )
            # Add any new headers from this session
            headers = headers | row_data.keys()
            session_list.append(row_data)
    header_options = set(self.request.GET.getlist("data_options"))
    header_list = get_response_headers(header_options, headers)

    return session_list, header_options, header_list


"""Construct portion of response overview JSON from paginated response data

    Args:
        paginator(Paginator): Serialized set of entries from the studies_responses table
        page_num(integer): The page of the paginator that is being processed
        header_options(list of strings): list of columns to include in response data

    Returns:
        chunk(string): Portion of the response overview for the page number of the paginator in question.
    """


def make_chunk(paginator, page_num, header_options):
    chunk = ""
    if page_num == 1:
        chunk = "[\n"
    chunk += ",\n".join(
        json.dumps(
            construct_response_dictionary(resp, RESPONSE_COLUMNS, header_options),
            indent="\t",  # Use tab rather than spaces to make file smaller (ex. 60MB -> 25MB)
            default=str,
        )
        for resp in paginator.page(page_num)
    )
    if page_num == paginator.page_range[-1]:
        chunk += "\n]"
    else:
        chunk += ",\n"
    return chunk


"""Writes session data to a temp CSV file and returns the path.

    Args:
        session_list(list of dicts): list of dicts representing rows of the csv
        header_list(list of strings): list of headers to include at top of csv

    Returns:
        (string): path to the temp file (caller is responsible for deletion)
    """


def write_overview_to_temp_file(session_list, header_list):
    tmp = tempfile.NamedTemporaryFile(
        delete=False, suffix=".csv", mode="w", encoding="utf-8"
    )
    tmp.write(",".join(header_list))
    for session_row in session_list:
        tmp.write(
            "\n"
            + ",".join(
                f'"{str(session_row[key])}"' if key in session_row else ""
                for key in header_list
            )
        )
    tmp.close()
    return tmp.name


"""Aggregates child data over responses and returns list of dictionaries for each row of csv

    Args:
        paginator(Paginator): Serialized set of entries from the studies_responses table
        study(Study): Query object for the given study
        header_options(list of strings): list of columns to include in response data

    Returns:
        session_list(list of dictionaries): list of dicts representing rows of child overview csv
        header_list(list of strings): list of headers to include in child overview csv
    """


def get_child_overview_csv(paginator, study, header_options):
    child_list = []
    session_list = []

    header_list = get_response_headers(header_options, set(CHILD_CSV_HEADERS))

    for page_num in paginator.page_range:
        page_of_responses = paginator.page(page_num)
        for resp in page_of_responses:
            row_data = flatten_dict(
                {
                    col.id: col.extractor(resp)
                    for col in RESPONSE_COLUMNS
                    if col.id in header_list
                }
            )
            if row_data["child__hashed_id"] not in child_list:
                child_list.append(row_data["child__hashed_id"])
                session_list.append(row_data)
    return session_list, header_list


"""Writes psych-ds formatted zip file based on all response data aggregated

    Args:
        paginator(Paginator): Serialized set of entries from the studies_responses table
        study(Study): Query object for the given study
        header_options(list of strings): list of selected headers from header_options
        study_uuid(string): uuid for study object, either truncated or untruncated
        truncate_uuids(boolean): Represents whether user has selected to truncate their uuids in filenames
        overview_path(string): path to temp file containing response overview CSV
        child_overview_path(string): path to temp file containing child overview CSV
        metadata_json(dict): JSON object for global metadata file (variableMeasured will be added)
        all_response_filename(string): filename for response overview file
        all_response_json_path(string): path to temp file containing all-responses JSON
        descriptions(dict): mapping of column ids to column descriptions
        header_list(list of strings): list of response overview column headers

    Returns:
        response(FileResponse): Formatted response object with constructed zipfile
    """


def build_zip_for_psychds(
    paginator,
    study,
    header_options,
    study_uuid,
    truncate_uuids,
    overview_path,
    child_overview_path,
    metadata_json,
    all_response_filename,
    all_response_json_path,
    descriptions,
    header_list,
):
    zipped_file = tempfile.NamedTemporaryFile(suffix=".zip")
    with zipfile.ZipFile(zipped_file, "w", zipfile.ZIP_DEFLATED) as zipped:
        # write frame data for each response directly into the zip, one at a time
        variables_measured = set()
        for page_num in paginator.page_range:
            page_of_responses = paginator.page(page_num)
            for resp in page_of_responses:
                response_uuid = resp.uuid.hex[:8] if truncate_uuids else resp.uuid.hex
                data = build_single_response_framedata_csv(resp)
                # collect column headers for variableMeasured metadata
                variables_measured |= {
                    column.strip('"')
                    for column in data.split("\n")[0].strip().split(",")
                }
                keywords = {"study": study_uuid, "response": response_uuid}
                filename = keyword_filename(keywords, "csv")
                sidecar_metadata = {
                    "response_uuid": resp.uuid.hex,
                    "eligibility": resp.eligibility,
                    "study_completed": resp.completed,
                }
                sidecar_filename = keyword_filename(keywords, "json")
                zipped.writestr(f"data/framedata-per-response/{filename}", data)
                zipped.writestr(
                    f"data/framedata-per-response/{sidecar_filename}",
                    json.dumps(sidecar_metadata, indent=4),
                )

        # mark response overview with identifiable keyword if identifiable columns were selected
        all_responses = "all-responses"
        all_children = "all-children"
        if IDENTIFIABLE_DATA_HEADERS & header_options:
            all_responses += "_identifiable-true"
            all_children += "_identifiable-true"

        # save response overview
        zipped.write(
            overview_path,
            f"data/overview/study-{study_uuid}_{all_responses}_data.csv",
        )
        # save children overview
        zipped.write(
            child_overview_path,
            f"data/overview/study-{study_uuid}_{all_children}_data.csv",
        )
        if not study.use_generator:
            # save study protocol
            zipped.writestr(
                "materials/study_protocol.json", json.dumps(study.structure, indent=4)
            )
        else:
            # save protocol generator
            zipped.writestr(
                "materials/protocol_generator.js",
                json.dumps(study.generator, indent=4),
            )
        # save informative README
        zipped.writestr(
            "README.md",
            PSYCHDS_README_STR.format(
                study_title=study.name,
                study_url=f'"{get_absolute_url(reverse("exp:study-responses-all", kwargs={"pk": study.id}))}"',
                download_date=str(
                    datetime.datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")
                ),
            ),
        )
        # save readme to use as an instructive filler for the demographics directory
        zipped.writestr(
            "data/demographic/README.md",
            DEMOGRAPHICS_README_STR,
        )
        # save readme to use as instructive filler for the videos directory
        zipped.writestr(
            "data/raw/video/README.md",
            VIDEOS_README_STR,
        )
        # save all responses json
        zipped.write(all_response_json_path, f"data/raw/{all_response_filename}")
        # save psychds-ignore file to avoid NOT_INCLUDED warnings
        zipped.writestr(
            ".psychds-ignore",
            PSYCHDS_IGNORE_STR,
        )
        study_ad = {
            "preview_summary": study.preview_summary,
            "short_description": study.short_description,
            "purpose": study.purpose,
            "compensation": study.compensation_description,
            "criteria": study.criteria,
            "criteria_expression": study.criteria_expression,
            "must_have_participated": [
                study.name for study in study.must_have_participated.all()
            ]
            if study.must_have_participated
            else "",
            "must_not_have_participated": [
                study.name for study in study.must_not_have_participated.all()
            ]
            if study.must_not_have_participated
            else "",
        }
        # save study ad info
        zipped.writestr(
            "materials/study_ad_info.json", f"{json.dumps(study_ad, indent=4)}"
        )
        # build variableMeasured from frame data headers + overview headers, then finalise metadata
        variables_measured |= set(header_list + CHILD_CSV_HEADERS)
        variables_measured_objects = [
            {
                "@type": "PropertyValue",
                "name": column,
                "description": descriptions[column.split(".")[0]],
            }
            for column in variables_measured
        ]
        metadata_json["variableMeasured"] = variables_measured_objects
        # save global metadata file
        zipped.writestr(
            "dataset_description.json", f"{json.dumps(metadata_json, indent=4)}"
        )

    zipped_file.seek(0)
    response = FileResponse(
        zipped_file,
        as_attachment=True,
        filename="{}--psychds.zip".format(study_name_for_files(study.name)),
    )
    return response


def build_framedata_dict_csv(writer, responses):
    response_paginator = Paginator(responses, RESPONSE_PAGE_SIZE)
    unique_frame_ids = set()
    event_keys = set()
    unique_frame_keys_dict = {}

    for page_num in response_paginator.page_range:
        page_of_responses = response_paginator.page(page_num)
        for resp in page_of_responses:
            this_resp_data = get_frame_data(resp)
            these_ids = {
                d.frame_id.partition("-")[2]
                for d in this_resp_data
                if d.frame_id != "global"
            }
            event_keys = event_keys | {
                d.key for d in this_resp_data if d.event_number != ""
            }
            unique_frame_ids = unique_frame_ids | these_ids
            for frame_id in these_ids:
                these_keys = {
                    d.key
                    for d in this_resp_data
                    if d.frame_id.partition("-")[2] == frame_id and d.event_number == ""
                }
                if frame_id in unique_frame_keys_dict:
                    unique_frame_keys_dict[frame_id] = (
                        unique_frame_keys_dict[frame_id] | these_keys
                    )
                else:
                    unique_frame_keys_dict[frame_id] = these_keys

    # Start with general descriptions of high-level headers (child_id, response_id, etc.)
    writer.writerows(
        [
            {"column": header, "description": description}
            for (header, description) in FRAME_DATA_HEADER_DESCRIPTIONS.items()
        ]
    )
    writer.writerow(
        {
            "possible_frame_id": "global",
            "frame_description": "Data not associated with a particular frame",
        }
    )

    # Add placeholders to describe each frame type
    unique_frame_ids = sorted(list(unique_frame_ids))
    for frame_id in unique_frame_ids:
        writer.writerow(
            {
                "possible_frame_id": "*-" + frame_id,
                "frame_description": "RESEARCHER: INSERT FRAME DESCRIPTION",
            }
        )
        unique_frame_keys = sorted(list(unique_frame_keys_dict[frame_id]))
        for k in unique_frame_keys:
            writer.writerow(
                {
                    "possible_frame_id": "*-" + frame_id,
                    "possible_key": k,
                    "key_description": "RESEARCHER: INSERT DESCRIPTION OF WHAT THIS KEY MEANS IN THIS FRAME",
                }
            )

    event_keys = sorted(list(event_keys))
    event_key_stock_descriptions = {
        "eventType": (
            "Descriptor for this event; determines what other data is available. Global event 'exitEarly' records "
            "cases where the participant attempted to exit the study early by closing the tab/window or pressing F1 "
            "or ctrl-X. RESEARCHER: INSERT DESCRIPTIONS OF PARTICULAR EVENTTYPES USED IN YOUR STUDY. (Note: you can "
            "find a list of events recorded by each frame in the frame documentation at "
            "https://lookit.github.io/ember-lookit-frameplayer, under the Events header.)"
        ),
        "exitType": (
            "Used in the global event exitEarly. Only value stored at this point is 'browserNavigationAttempt'"
        ),
        "lastPageSeen": (
            "Used in the global event exitEarly. Index of the frame the participant was on before exit attempt."
        ),
        "pipeId": (
            "Recorded by any event in a video-capture-equipped frame. Internal video ID used by Pipe service; only "
            "useful for troubleshooting in rare cases."
        ),
        "streamTime": (
            "Recorded by any event in a video-capture-equipped frame. Indicates time within webcam "
            "video (videoId) to nearest 0.1 second. If recording has not started yet, may be 0 or null."
        ),
        "timestamp": "Recorded by all events. Timestamp of event in format e.g. 2019-11-07T17:14:43.626Z",
        "videoId": (
            "Recorded by any event in a video-capture-equipped frame. Filename (without .mp4 extension) of video "
            "currently being recorded."
        ),
    }
    for k in event_keys:
        writer.writerow(
            {
                "possible_frame_id": "any (event data)",
                "possible_key": k,
                "key_description": event_key_stock_descriptions.get(
                    k, "RESEARCHER: INSERT DESCRIPTION OF WHAT THIS EVENT KEY MEANS"
                ),
            }
        )


def build_single_response_framedata_csv(response):
    """
    Builds CSV file contents for frame-level data from a single response. Used for both
    building zip archive of all response data & offering individual-file downloads on individual responses view.
    """

    this_resp_data = get_frame_data(response)
    output, writer = csv_namedtuple_writer(FrameDataRow)
    writer.writerows(this_resp_data)

    return output.getvalue()


"""Builds an appropriate metadata JSON for the study at hand, in psych-DS format.

    Args:
        study(Study): Query object for the given study

    Returns:
        metadata_json(dict): JSON object representing global metadata file
    """


def build_metadata_object(study):
    metadata_json = {
        "@context": "https://schema.org/",
        "@type": "Dataset",
        "name": study.name,
        "description": study.short_description,
    }
    # if study has a creator
    if study.creator:
        metadata_json["creator"] = {
            "@type": "Person",
            "@id": "[A unique URI such as an ORCID ID works best here]",
            "email": "",
        }
        # if given name is not not and not blank (both possible given study model)
        if study.creator.given_name and study.creator.given_name != "":
            metadata_json["creator"]["givenName"] = study.creator.given_name
        # if family name is not not and not blank (both possible given study model)
        if study.creator.family_name and study.creator.family_name != "":
            metadata_json["creator"]["familyName"] = study.creator.given_name
        if study.lab:
            metadata_json["creator"]["affiliation"] = {
                "@type": "Organization",
                "email": study.lab.contact_email,
                "name": study.lab.name,
                "description": study.lab.description,
                "founder": {
                    "@type": "Person",
                    "name": study.lab.principal_investigator_name,
                },
            }
            if study.lab.lab_website != "":
                metadata_json["creator"]["affiliation"]["@id"] = study.lab.lab_website
            if study.lab.institution != "":
                metadata_json["creator"]["affiliation"]["parentOrganization"] = {
                    "@type": "Organization",
                    "name": study.lab.institution,
                }

    return metadata_json


class ResponseDownloadMixin(CanViewStudyResponsesMixin, MultipleObjectMixin):
    model = Response
    paginate_by = 10
    ordering = "id"

    def get_queryset(self):
        study = self.study
        return study.responses_for_researcher(self.request.user).order_by(
            self.get_ordering()
        )


class DemographicDownloadMixin(CanViewStudyResponsesMixin, MultipleObjectMixin):
    model = Response
    paginate_by = 10
    ordering = "id"

    def get_queryset(self):
        study = self.study
        return (
            study.responses_for_researcher(self.request.user)
            .order_by(self.get_ordering())
            .select_related("child", "child__user", "study", "demographic_snapshot")
            .values(
                "uuid",
                "date_created",
                "child__user__uuid",
                "study__uuid",
                "study__salt",
                "study__hash_digits",
                "demographic_snapshot__uuid",
                "demographic_snapshot__created_at",
                "demographic_snapshot__number_of_children",
                "demographic_snapshot__child_birthdays",
                "demographic_snapshot__number_of_guardians",
                "demographic_snapshot__us_race_ethnicity_identification",
                "demographic_snapshot__age",
                "demographic_snapshot__gender",
                "demographic_snapshot__education_level",
                "demographic_snapshot__annual_income",
                "demographic_snapshot__additional_comments",
                "demographic_snapshot__country",
                "demographic_snapshot__state",
                "demographic_snapshot__density",
                "demographic_snapshot__lookit_referrer",
                "demographic_snapshot__extra",
            )
        )


# Unsettled responses this close to settling are highlighted
SETTLES_SOON_DAYS = 3


def settlement_countdown(date_created, now):
    """When an unsettled response created at date_created is expected to settle, and how soon."""
    settles_at = expected_settlement_time(date_created, now)
    seconds_left = int((settles_at - now).total_seconds())
    days_left = seconds_left // 86400
    return {
        "settles_at": settles_at,
        "seconds_left": seconds_left,
        "days_left": days_left,
        "soon": days_left < SETTLES_SOON_DAYS,
    }


def consent_ruling_tally_note(response, override):
    """How a new consent ruling would affect an unsettled response's tallied status.

    Mirrors Response.compute_is_tallied for internal studies (the only ones with a consent
    manager). Every response listed in this view has completed the consent frame.
    Returns a key for the note shown in the consent manager, or None.
    """
    if response["is_tallied"]:
        return "override_tallied" if override is not None else "reject_untallies"
    if override is not None:
        return "override_untallied"
    if not response["completed"]:
        return "incomplete"
    eligibility = response["eligibility"]
    if eligibility and ResponseEligibility.ELIGIBLE not in eligibility:
        return "ineligible"
    if response["current_ruling"] == REJECTED:
        return "accept_tallies"
    return None


def tally_if_accepted(response):
    """The tallied status a response would have with an accepted or pending consent ruling.

    For the consent manager's Session Data, where the current status alone is misleading for
    rejected consents. Mirrors Response.compute_is_tallied for internal studies without the
    rejection check. Expects the effective (override-aware) is_tallied, as set up in
    StudyResponsesConsentManager. Returns whether it would be tallied, and why it can't change
    (None if it depends on the response itself).
    """
    if response["is_preview"]:
        return {"tallied": False, "reason": "preview"}
    if response["tally_overridden"]:
        return {"tallied": response["is_tallied"], "reason": "researcher override"}
    if response["tally_settled"]:
        return {"tallied": response["is_tallied"], "reason": "settled"}
    eligibility = response["eligibility"]
    eligible = not eligibility or ResponseEligibility.ELIGIBLE in eligibility
    return {"tallied": bool(response["completed"] and eligible), "reason": None}


class StudyResponsesList(CanViewStudyResponsesMixin, generic.ListView):
    """
    View to display a list of study responses.
    """

    template_name = "studies/study_responses.html"
    model = Response

    def get_queryset(self):
        study = self.study
        return (
            study.responses_for_researcher(self.request.user)
            .order_by("-date_created")
            .select_related("study_type", "child", "demographic_snapshot")
            .prefetch_related(
                "consent_rulings__arbiter",
                Prefetch(
                    "feedback",
                    queryset=Feedback.objects.select_related("researcher").order_by(
                        "-id"
                    ),
                ),
                Prefetch(
                    "videos",
                    queryset=Video.objects.only("id", "full_name", "response_id"),
                    to_attr="prefetched_videos",
                ),
            )
        )

    def get_context_data(self, **kwargs):
        """
        In addition to the study, adds several items to the context dictionary.
        """
        context = super().get_context_data(**kwargs)
        context["study"] = study = self.study
        columns_included_in_summary = study.columns_included_in_summary()
        columns_included_in_status = study.columns_included_in_status()

        columns_included_in_table = [
            "child__hashed_id",
            "child__name",
            "response__uuid",
            "response__id",
            "response__status",
            "response__completed",
            "response__is_preview",
            "response__researcher_payment_status",
            "response__researcher_session_status",
            "response__researcher_star",
            "response__is_tallied",
        ]

        context["session_status_options"] = list(Response.SESSION_STATUS_CHOICES)
        context["payment_status_options"] = list(Response.PAYMENT_STATUS_CHOICES)

        response_data = []
        now = timezone.now()
        for resp in context["object_list"]:
            # Info needed for table display of individual responses
            this_resp_data = {
                col.id: col.extractor(resp)
                for col in RESPONSE_COLUMNS
                if col.id in columns_included_in_table
            }
            # Exception - store actual date object for date created
            this_resp_data["response__date_created"] = resp.date_created
            # Settled responses can no longer have their tallied status changed
            this_resp_data["response__tally_settled"] = resp.is_tally_settled
            this_resp_data.update(self.settlement_display(resp, now))
            this_resp_data["child_id_slug"] = (
                f"{this_resp_data['child__hashed_id']}-{slugify(this_resp_data['child__name'] or '')}"
            )
            # info needed for summary table shown at right
            this_resp_data["summary"] = [
                {
                    "name": col.name,
                    "value": col.extractor(resp),
                    "description": col.description,
                }
                for col in RESPONSE_COLUMNS
                if col.id in columns_included_in_summary
            ]
            # info needed for response status table
            this_resp_data["status"] = [
                {
                    "name": col.name,
                    "value": col.extractor(resp),
                    "description": col.description,
                }
                for col in RESPONSE_COLUMNS
                if col.id in columns_included_in_status
            ]

            this_resp_data["videos"] = [
                {
                    "pk": v.id,
                    "display_name": (
                        v.full_name.replace(
                            "videoStream_{}_".format(study.uuid), "..."
                        ).replace("_{}_".format(resp.uuid), "...")
                    ),
                }
                for v in getattr(resp, "prefetched_videos", [])
            ]
            response_data.append(this_resp_data)
        context["response_data"] = response_data
        # Responses created before this never settle; the settlement column shows a dash for them
        context["tally_settlement_starts_at"] = (
            settings.ACCOUNTING_TALLY_SETTLEMENT_STARTS_AT
        )
        context["data_options"] = [col for col in RESPONSE_COLUMNS if col.optional]
        context["can_view_regular_responses"] = self.request.user.has_study_perms(
            StudyPermission.READ_STUDY_RESPONSE_DATA, context["study"]
        )
        context["can_view_preview_responses"] = self.request.user.has_study_perms(
            StudyPermission.READ_STUDY_PREVIEW_DATA, context["study"]
        )
        context["can_edit_feedback"] = self.request.user.has_study_perms(
            StudyPermission.EDIT_STUDY_FEEDBACK, context["study"]
        )

        preview_only = not self.request.user.has_study_perms(
            StudyPermission.CODE_STUDY_CONSENT, study
        )
        if study.study_type.is_external:
            context["summary_statistics"] = get_summary_statistics_external(
                study, preview_only
            )
            context["response_type_counts"] = get_response_type_counts_external(study)
        else:
            # There is some overlap in the DB queries for get_consent_statistics and get_response_type_counts.
            # This probably isn't the bottleneck for page load time, and they have different base querysets and purposes.
            # But if we want to reduce the query count, we could try to combine them into a single SQL/annotation here.
            context["summary_statistics"] = get_consent_statistics(
                study.id, preview_only
            )
            context["response_type_counts"] = get_response_type_counts(study)
            context["pending_consent_settlement"] = self.pending_consent_settlement(
                study, now
            )

        return context

    def settlement_display(self, resp, now):
        """Values for the tally settlement column of the responses table.

        `settlement_sort` orders unsettled responses by time left (soonest first), then settled
        responses, then responses that are too old to ever settle, then previews. Previews settle
        too, but researchers can't change their tally, so the table doesn't show their settlement.
        """
        if resp.is_preview:
            return {"response__settlement_sort": 4 * 10**9}
        if resp.is_tally_settled:
            return {"response__settlement_sort": 2 * 10**9}
        if not can_settle(resp.date_created):
            return {"response__settlement_sort": 3 * 10**9}
        countdown = settlement_countdown(resp.date_created, now)
        return {
            "response__settlement_sort": countdown["seconds_left"],
            "response__tally_settles_at": countdown["settles_at"],
            "response__tally_days_left": countdown["days_left"],
            "response__tally_settles_soon": countdown["soon"],
        }

    def pending_consent_settlement(self, study, now):
        """Warning data for pending-consent responses that will settle as tallied, or None."""
        pending = get_unsettled_pending_consent_tallied(study)
        if not pending["count"]:
            return None
        countdown = settlement_countdown(pending["earliest_date_created"], now)
        return {
            "count": pending["count"],
            "first_settles_at": countdown["settles_at"],
            "first_days_left": countdown["days_left"],
            "soon": countdown["soon"],
        }

    def build_video_display_name(self, study_uuid, response_uuid, vid_name):
        """
        Strips study_uuid and response_uuid out of video responses titles for better display.
        """
        return ". . ." + ". . .".join(
            vid_name.split(study_uuid + "_")[1].split("_" + response_uuid + "_")
        )


class StudySingleResponseDownload(ResponseDownloadMixin, View):
    """
    Download a single study response in the selected format with selected headers.
    """

    def get(self, *args, **kwargs):
        data_type = self.request.GET.get("data-type-selector", None)
        if data_type not in ["json", "csv", "framedata"]:
            raise SuspiciousOperation

        response_id = self.request.GET.get("response_id", None)
        try:
            resp = self.get_queryset().get(pk=response_id)
        except ObjectDoesNotExist:
            raise SuspiciousOperation

        study = self.study
        header_options = set(self.request.GET.getlist("data_options"))
        extension = "json" if data_type == "json" else "csv"

        if data_type == "json":
            filename_ending = "_frames"
        elif IDENTIFIABLE_DATA_HEADERS & header_options:
            filename_ending = "_identifiable"
        else:
            filename_ending = ""

        filename = "{}_{}{}.{}".format(
            study_name_for_files(study.name),
            str(resp.uuid),
            filename_ending,
            extension,
        )

        if data_type == "json":
            cleaned_data = json.dumps(
                construct_response_dictionary(resp, RESPONSE_COLUMNS, header_options),
                indent="\t",
                default=str,
            )
        elif data_type == "csv":
            row_data = flatten_dict(
                {col.id: col.extractor(resp) for col in RESPONSE_COLUMNS}
            )
            header_list = get_response_headers(header_options, row_data.keys())
            output, writer = csv_dict_output_and_writer(header_list)
            writer.writerow(row_data)
            cleaned_data = output.getvalue()
        elif data_type == "framedata":
            cleaned_data = build_single_response_framedata_csv(resp)
        else:
            raise SuspiciousOperation
        response = HttpResponse(cleaned_data, content_type="text/{}".format(extension))
        set_content_disposition(response, filename)
        return response


class StudyResponseVideoAttachment(
    ResearcherLoginRequiredMixin, UserPassesTestMixin, StudyLookupMixin, View
):
    """
    View that redirects to a requested video for a study response.
    """

    raise_exception = True

    @cached_property
    def video(self):
        # Only select the video from consented videos for this study
        return self.study.videos_for_consented_responses.get(
            pk=self.kwargs.get("video")
        )

    def can_view_this_video(self):
        user = self.request.user
        study = self.study
        video = self.video

        return user.is_researcher and (
            (
                user.has_study_perms(StudyPermission.READ_STUDY_RESPONSE_DATA, study)
                and not video.response.is_preview
            )
            or (
                user.has_study_perms(StudyPermission.READ_STUDY_PREVIEW_DATA, study)
                and video.response.is_preview
            )
        )

    test_func = can_view_this_video

    def get(self, request, *args, **kwargs):
        view_url = self.video.view_url
        download_url = self.video.download_url

        if self.request.GET.get("mode") == "download":
            return redirect(download_url)
        else:
            return redirect(view_url)


class StudyResponseSubmitFeedback(
    ResearcherLoginRequiredMixin, UserPassesTestMixin, StudyLookupMixin, View
):
    """
    View to create or edit response feedback.
    """

    raise_exception = True

    def user_can_edit_feedback(self):
        user = self.request.user
        study = self.study
        # First check user has permission to be editing feedback from this study at all
        if not user.is_researcher and user.has_study_perms(
            StudyPermission.EDIT_STUDY_FEEDBACK, study
        ):
            return False
        # Check that the feedback_id (if given) is from this study
        feedback_id = self.request.POST.get("feedback_id", None)
        if feedback_id:
            try:
                feedback = Feedback.objects.get(id=feedback_id)
            except ObjectDoesNotExist:
                return False
            if feedback.response.study_id != study.pk:
                return False
        # Check that the response_id (if given) is from this study
        response_id = self.request.POST.get("response_id", None)
        if response_id:
            try:
                response = Response.objects.get(id=int(response_id))
            except ObjectDoesNotExist:
                return False
            if response.study_id != study.pk:
                return False
        return True

    test_func = user_can_edit_feedback

    def post(self, request, *args, **kwargs):
        """
        Create or edit feedback. Pass feedback_id to edit existing feedback, or response_id to create new
        feedback for that response.
        """
        form_data = self.request.POST
        user = self.request.user
        study = self.study

        feedback_id = form_data.get("feedback_id", None)
        comment = form_data.get("comment", "")

        if feedback_id:
            Feedback.objects.filter(id=feedback_id).update(comment=comment)
        else:
            response_id = int(form_data.get("response_id"))
            Feedback.objects.create(
                response_id=response_id, researcher=user, comment=comment
            )

        return HttpResponseRedirect(
            reverse("exp:study-responses-list", kwargs=dict(pk=study.pk))
        )


class StudyResponseSetResearcherFields(
    ResearcherLoginRequiredMixin, StudyLookupMixin, UserPassesTestMixin, View
):
    """
    View to edit researcher-editable fields in Responses: session status, payment status, star.
    """

    EDITABLE_FIELDS = [
        "researcher_session_status",
        "researcher_payment_status",
        "researcher_star",
        "is_tallied",
    ]

    def user_can_edit_response(self):
        user = self.request.user
        study = self.study
        # First check user has permission to be editing response from this study - use same permissions as editing feedback
        return user.is_researcher and user.has_study_perms(
            StudyPermission.EDIT_STUDY_FEEDBACK, study
        )

    test_func = user_can_edit_response

    def _validate_value(self, field_id, value):
        """Return an error message string if value is invalid for field_id, else None."""
        if field_id == "researcher_session_status":
            if value not in Response.SESSION_STATUS_CHOICES:
                return (
                    f"Session Status must be one of {Response.SESSION_STATUS_CHOICES}."
                )
        elif field_id == "researcher_payment_status":
            if value not in Response.PAYMENT_STATUS_CHOICES:
                return (
                    f"Payment Status must be one of {Response.PAYMENT_STATUS_CHOICES}."
                )
        elif field_id in ("researcher_star", "is_tallied"):
            label = (
                "Star field" if field_id == "researcher_star" else "Tallied Response"
            )
            if not isinstance(value, bool):
                return f"{label} must be a boolean value."
        return None

    def _build_is_tallied_update_data(self, study, was_at_max, now_tallied):
        """Return additional response data keys after saving an is_tallied change."""
        study.check_and_pause_if_at_max_responses(send_researcher_email=True)
        paused_for_points = now_tallied and study.check_and_pause_if_out_of_points()
        study.refresh_from_db()
        extra = {}
        if was_at_max and not study.has_reached_max_responses:
            extra["message"] = (
                f"Your study has dropped back below the response limit: "
                f"{study.tallied_response_count}/{study.max_responses}"
            )
        elif not was_at_max and study.has_reached_max_responses:
            extra["message"] = (
                f"Your study has reached the response limit and has been automatically paused: "
                f"{study.tallied_response_count}/{study.max_responses}"
            )
        elif paused_for_points:
            extra["message"] = points_gate.PAUSED_FOR_POINTS_MESSAGE
        extra["counts"] = (
            get_response_type_counts_external(study)
            if study.study_type.is_external
            else get_response_type_counts(study)
        )
        return extra

    def post(self, request, *args, **kwargs):
        """
        Edit the researcher-editable fields in the Individual Responses table. Pass field and response_id to edit that response field.
        """
        data = json.loads(request.body)
        response_id = data.get("responseId")
        field_id = data.get("field")
        value = data.get("value")

        if response_id is None or field_id is None or value is None:
            return JsonResponse(
                {
                    "error": f"Invalid request: One or more of the required arguments is missing. "
                    f"Response ID {response_id}, field {field_id}, and/or value {value}."
                },
                status=400,
            )

        try:
            response_obj = Response.objects.get(id=response_id)
        except ObjectDoesNotExist:
            return JsonResponse(
                {
                    "error": f"Invalid request: Response object {response_id} does not exist"
                },
                status=400,
            )

        if response_obj.study_id != self.study.pk:
            return JsonResponse(
                {
                    "error": f"Invalid request: Response object {response_id} is not from this study."
                },
                status=400,
            )

        if field_id not in self.EDITABLE_FIELDS:
            return JsonResponse(
                {"error": f"Invalid request: Invalid field {field_id}"}, status=400
            )

        value_error = self._validate_value(field_id, value)
        if value_error:
            return JsonResponse(
                {"error": f"Invalid request: {value_error}"}, status=400
            )

        study = self.study
        was_at_max = (
            (study.max_responses is not None and study.has_reached_max_responses)
            if field_id == "is_tallied"
            else False
        )

        db_field = (
            "is_tallied_researcher_override" if field_id == "is_tallied" else field_id
        )
        setattr(response_obj, db_field, value)
        try:
            # Write only the edited field, so that this doesn't overwrite changes made to the
            # response since it was loaded (e.g. new exp_data, or the tally settling).
            # date_modified is auto_now, but is only updated if it's included here.
            response_obj.save(update_fields=[db_field, "date_modified"])
        except ValidationError as e:
            # e.g. changing the tallied status of a response whose tally has settled
            return JsonResponse(
                {"error": " ".join(e.messages)},
                status=400,
            )
        except Exception as e:
            logger.exception(
                f"An error occurred while trying to save researcher-editable response field: {e}"
            )
            raise

        response_data = {
            "success": f"Response {response_id} field {field_id} updated to {value}"
        }
        if field_id == "is_tallied":
            response_data.update(
                self._build_is_tallied_update_data(
                    study, was_at_max, response_obj.effective_is_tallied
                )
            )
        return JsonResponse(response_data, status=200)


class StudyResponsesConsentManager(
    ResearcherLoginRequiredMixin,
    UserPassesTestMixin,
    SingleObjectFetchProtocol[Study],
    generic.DetailView,
):
    """Manage consent videos from here: approve or reject as evidence of informed consent."""

    template_name = "studies/study_responses_consent_ruling.html"
    queryset = Study.objects.all()
    raise_exception = True

    def user_can_code_consent(self):
        user = self.request.user
        study = self.get_object()
        return user.is_researcher and (
            user.has_study_perms(StudyPermission.CODE_STUDY_CONSENT, study)
            or user.has_study_perms(StudyPermission.CODE_STUDY_PREVIEW_CONSENT, study)
        )

    test_func = user_can_code_consent

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # Need to prefetch our responses with consent-footage videos.
        study = context["study"]
        # TODO: technically should not grant access to consent videos for preview data unless has that perm
        # (or should clearly indicate that code_study_consent means preview + actual data)
        preview_only = not self.request.user.has_study_perms(
            StudyPermission.CODE_STUDY_CONSENT, study
        )
        responses = get_responses_with_current_rulings_and_videos(
            study.id, preview_only
        )

        context["loaded_responses"] = responses
        context["summary_statistics"] = get_consent_statistics(study.id, preview_only)

        # Using a map for arbitrarily structured data - lists and objects that we can't just trivially shove onto
        # data-* properties in HTML
        response_key_value_store = {}
        now = timezone.now()

        paginator = Paginator(responses, RESPONSE_PAGE_SIZE)
        for page_num in paginator.page_range:
            page_of_responses = paginator.page(page_num)
            # "withdrawn" is a Response model property that's read from the exit frame in exp_data, not a database
            # column, so .values() can't return it. Get it from the Response objects instead, in one query
            # per page.
            withdrawn_by_id = {
                r.id: r.withdrawn
                for r in Response.objects.filter(
                    id__in=[response["id"] for response in page_of_responses]
                )
                .select_related("study_type")
                .only("id", "exp_data", "study_type")
            }
            # two jobs - generate statistics and populate k/v store.
            for response in page_of_responses:
                response_json = response_key_value_store[str(response["uuid"])] = {}

                response["uuid"] = str(response.pop("uuid"))
                response_json["videos"] = response.pop("videos")

                # Tallied/settlement status for non-preview responses. A researcher override takes
                # precedence over the system's tallied status, and isn't changed by a consent
                # ruling.
                override = response.pop("is_tallied_researcher_override")
                # Need to use 'is not None' to detect the presence/abscence of a researcher override,
                # because False is a valid value (meaning 'mark as untallied')
                response["tally_overridden"] = override is not None
                # If an override is set, replace is_tallied with that value
                if override is not None:
                    response["is_tallied"] = override
                response["tally_settled"] = response.pop("tally_settled_at") is not None
                if not (response["is_preview"] or response["tally_settled"]):
                    if can_settle(response["date_created"]):
                        response["tally"] = settlement_countdown(
                            response["date_created"], now
                        )
                    # If it's still possible to change the tally status, then add a note
                    # about how it might be affected by the consent ruling
                    response["tally_note"] = consent_ruling_tally_note(
                        response, override
                    )

                response_json["details"] = {
                    "general": {
                        "tally_if_accepted": tally_if_accepted(response),
                        "id": response["id"],
                        "uuid": response["uuid"],
                        "date_created": str(response["date_created"]),
                        "completed": response.pop("completed"),
                        "eligibility": response.get("eligibility") or [],
                        "withdrawn": withdrawn_by_id[response["id"]],
                        "is_preview": response["is_preview"],
                        "sequence": json.dumps(response.pop("sequence")),
                        "global_event_timings": json.dumps(
                            response.pop("global_event_timings")
                        ),
                    },
                    "participant": {
                        "hashed_id": hash_participant_id(response),
                        "uuid": str(response.pop("child__user__uuid")),
                        "nickname": response.pop("child__user__nickname"),
                        "country": response.pop("demographic_snapshot__country"),
                        "state": response.pop("demographic_snapshot__state"),
                    },
                    "child": {
                        "hashed_id": hash_child_id(response),
                        "uuid": str(response.pop("child__uuid")),
                        "name": response.pop("child__given_name"),
                        "birthday": str(response.pop("child__birthday")),
                        "gender": response.pop("child__gender"),
                        "additional_information": response.pop(
                            "child__additional_information"
                        ),
                    },
                }

        # TODO: Use json_script template tag to create JSON that can be used in Javascript
        #       (see https://docs.djangoproject.com/en/3.0/ref/templates/builtins/#json-script)
        context["response_key_value_store"] = json.dumps(response_key_value_store)

        return context

    def _add_study_change_messages(self, study, was_at_max, was_active):
        """Tell the user if saving consent rulings moved the study past its response limit,
        in either direction, or paused it because its lab has no points.

        ``was_at_max`` and ``was_active`` describe the study before the rulings were saved.
        """
        study.refresh_from_db()
        is_now_at_max = (
            study.max_responses is not None and study.has_reached_max_responses
        )
        if study.max_responses is not None:
            if was_at_max and not is_now_at_max:
                messages.info(
                    self.request,
                    f"Your study has dropped back below the response limit: "
                    f"{study.tallied_response_count}/{study.max_responses}",
                )
            elif not was_at_max and is_now_at_max:
                messages.warning(
                    self.request,
                    f"Your study has reached the response limit and has been automatically paused: "
                    f"{study.tallied_response_count}/{study.max_responses}",
                )
        if was_active and study.state == "paused" and not is_now_at_max:
            # Accepting consent tallied a response, and the lab had run out of points.
            messages.warning(self.request, points_gate.PAUSED_FOR_POINTS_MESSAGE)

    def post(self, request, *args, **kwargs):
        """This is where consent rulings are submitted."""
        form_data = self.request.POST
        user = self.request.user
        study = self.get_object()
        was_at_max = study.max_responses is not None and study.has_reached_max_responses
        was_active = study.state == "active"
        preview_only = not self.request.user.has_study_perms(
            StudyPermission.CODE_STUDY_CONSENT, study
        )
        # Only allow any action on preview responses unless full perms
        responses = study.responses
        if preview_only:
            responses = responses.filter(is_preview=True)

        comments = json.loads(form_data.get("comments"))

        # We now accept pending rulings to reverse old reject/approve decisions.
        for ruling in ("accepted", "rejected", "pending"):
            judged_responses = responses.filter(uuid__in=form_data.getlist(ruling))
            for response in judged_responses:
                response.consent_rulings.create(
                    action=ruling,
                    arbiter=user,
                    comments=comments.pop(str(response.uuid), None),
                )
                response.save()

                # if there are any comments left over, these will count as new rulings that are the same as the last.
        if comments:
            for resp_uuid, comment in comments.items():
                response = responses.get(uuid=resp_uuid)
                response.consent_rulings.create(
                    action=response.most_recent_ruling, arbiter=user, comments=comment
                )

        self._add_study_change_messages(study, was_at_max, was_active)

        return HttpResponseRedirect(
            reverse(
                "exp:study-responses-consent-manager",
                kwargs=dict(pk=self.get_object().pk),
            )
        )

    def get(self, request, *args, **kwargs):
        if self.get_object().study_type.is_external:
            messages.error(request, "There is no consent manager for external studies.")
            return HttpResponseRedirect(reverse("exp:study", kwargs=kwargs))
        else:
            return super().get(request, *args, **kwargs)


class StudyResponsesSummary(
    CanViewStudyResponsesMixin, SingleObjectFetchProtocol[Study], generic.DetailView
):
    """
    View showing response count summary statistics for a study.
    """

    template_name = "studies/study_responses_count_summary.html"
    queryset = Study.objects.all()
    http_method_names = ["get"]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        study = context["study"]
        preview_only = not self.request.user.has_study_perms(
            StudyPermission.CODE_STUDY_CONSENT, study
        )
        if study.study_type.is_external:
            context["summary_statistics"] = get_summary_statistics_external(
                study, preview_only
            )
            context["response_type_counts"] = get_response_type_counts_external(study)
        else:
            context["summary_statistics"] = get_consent_statistics(
                study.id, preview_only
            )
            context["response_type_counts"] = get_response_type_counts(study)
        return context


class StudyResponsesAll(
    CanViewStudyResponsesMixin, SingleObjectFetchProtocol[Study], generic.DetailView
):
    """
    StudyResponsesAll shows a variety of download options for response and child data
    from a given study. (It does not actually show any data.)
    """

    template_name = "studies/study_responses_all.html"
    queryset = Study.objects.all()
    http_method_names = ["get"]

    def get_context_data(self, **kwargs):
        """
        In addition to the study, adds several items to the context dictionary.
        """
        context = super().get_context_data(**kwargs)
        study = self.study
        context["n_responses"] = (
            context["study"].responses_for_researcher(self.request.user).count()
        )
        if study.study_type.is_external:
            context["response_type_counts"] = get_response_type_counts_external(study)
        else:
            context["response_type_counts"] = get_response_type_counts(study)
        context["data_options"] = [col for col in RESPONSE_COLUMNS if col.optional]
        context["can_delete_preview_data"] = self.request.user.has_study_perms(
            StudyPermission.DELETE_ALL_PREVIEW_DATA, context["study"]
        )
        context["can_view_regular_responses"] = self.request.user.has_study_perms(
            StudyPermission.READ_STUDY_RESPONSE_DATA, context["study"]
        )
        context["can_view_preview_responses"] = self.request.user.has_study_perms(
            StudyPermission.READ_STUDY_PREVIEW_DATA, context["study"]
        )
        preview_only = not self.request.user.has_study_perms(
            StudyPermission.CODE_STUDY_CONSENT, study
        )
        if study.study_type.is_external:
            context["summary_statistics"] = get_summary_statistics_external(
                study, preview_only
            )
        else:
            context["summary_statistics"] = get_consent_statistics(
                study.id, preview_only
            )
        return context


class StudyDeletePreviewResponses(
    ResearcherLoginRequiredMixin,
    UserPassesTestMixin,
    SingleObjectFetchProtocol[Study],
    SingleObjectMixin,
    View,
):
    queryset = Study.objects.all()

    def user_can_delete_preview_data(self):
        user = self.request.user
        study = self.get_object()
        return user.is_researcher and user.has_study_perms(
            StudyPermission.DELETE_ALL_PREVIEW_DATA, study
        )

    test_func = user_can_delete_preview_data

    def post(self, request, *args, **kwargs):
        """
        Post method on all responses view handles the  'delete all preview data' button.
        """
        study = self.get_object()
        # Note: delete all, not just consented!
        preview_responses = study.responses.filter(is_preview=True).prefetch_related(
            "videos", "consent_rulings", "feedback"
        )
        paginator = Paginator(preview_responses.order_by("id"), RESPONSE_PAGE_SIZE)
        for page_num in paginator.page_range:
            page_of_responses = paginator.page(page_num)
            for resp in page_of_responses:
                # response logs, consent rulings, feedback, videos will all be deleted
                # via cascades - videos will be removed from S3 also on pre_delete hook
                resp.delete()

        return study_responses_all(study)


class StudyResponsesJSON(ResponseDownloadMixin, generic.list.ListView):
    """
    Hitting this URL downloads all study responses in JSON format.
    """

    # Smaller pagination because individual responses may be large and we don't want the json representing 100
    # responses in memory
    paginate_by = 1

    def render_to_response(self, context, **response_kwargs):
        paginator = context["paginator"]
        study = self.study
        header_options = set(self.request.GET.getlist("data_options"))
        filename = "{}_{}.json".format(
            study_name_for_files(study.name),
            "all-responses"
            + ("-identifiable" if IDENTIFIABLE_DATA_HEADERS & header_options else ""),
        )

        response = StreamingHttpResponse(
            (
                make_chunk(paginator, page_num, header_options)
                for page_num in paginator.page_range
            ),
            content_type="text/json",
        )
        set_content_disposition(response, filename)
        return response


class StudyResponsesCSV(ResponseDownloadMixin, generic.list.ListView):
    """
    Hitting this URL downloads a summary of all study responses in CSV format.
    """

    def render_to_response(self, context, **response_kwargs):
        paginator = context["paginator"]
        study = self.study

        session_list, header_options, header_list = get_study_responses_csv(
            self, paginator, study
        )
        tmp = tempfile.NamedTemporaryFile(suffix=".csv")
        text_wrapper = io.TextIOWrapper(tmp, encoding="utf-8", newline="")
        writer = csv.DictWriter(
            text_wrapper,
            quoting=csv.QUOTE_NONNUMERIC,
            fieldnames=header_list,
            restval="",
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(session_list)
        text_wrapper.flush()
        text_wrapper.detach()
        tmp.seek(0)

        all_responses = "all-responses"
        if IDENTIFIABLE_DATA_HEADERS & header_options:
            all_responses += "-identifiable"

        filename = csv_filename(study, all_responses)
        return FileResponse(
            tmp, as_attachment=True, filename=filename, content_type=CONTENT_TYPE
        )


class StudyResponsesDictCSV(CanViewStudyResponsesMixin, View):
    """
    Hitting this URL downloads a data dictionary for the study response summary in CSV format. Does not depend on actual response data.
    """

    def build_summary_dict_csv(self, optional_headers_selected_ids):
        """
        Builds CSV file contents for data dictionary corresponding to the overview CSV
        """

        descriptions = {col.id: col.description for col in RESPONSE_COLUMNS}
        header_list = get_response_headers(
            optional_headers_selected_ids, descriptions.keys()
        )
        all_descriptions = [
            {"column": header, "description": descriptions[header]}
            for header in header_list
        ]
        output, writer = csv_dict_output_and_writer(["column", "description"])
        writer.writerows(all_descriptions)
        return output.getvalue()

    def get(self, request, *args, **kwargs):
        study = self.study
        header_options = self.request.GET.getlist("data_options")
        cleaned_data = self.build_summary_dict_csv(header_options)
        filename = csv_filename(study, "all-responses-dict")
        response = HttpResponse(cleaned_data, content_type=CONTENT_TYPE)
        set_content_disposition(response, filename)
        return response


class StudyChildrenCSV(ResponseDownloadMixin, generic.list.ListView):
    """
    Hitting this URL downloads a summary of all children who participated in CSV format.
    """

    def render_to_response(self, context, **response_kwargs):
        paginator = context["paginator"]
        study = self.study

        header_options = set(self.request.GET.getlist("data_options"))

        # Loop through responses to get child overview data
        session_list, header_list = get_child_overview_csv(
            paginator, study, header_options
        )

        tmp = tempfile.NamedTemporaryFile(suffix=".csv")
        text_wrapper = io.TextIOWrapper(tmp, encoding="utf-8", newline="")
        writer = csv.DictWriter(
            text_wrapper,
            quoting=csv.QUOTE_NONNUMERIC,
            fieldnames=header_list,
            restval="",
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(session_list)
        text_wrapper.flush()
        text_wrapper.detach()
        tmp.seek(0)

        filename = "all-children{}".format(
            ("-identifiable" if IDENTIFIABLE_DATA_HEADERS & header_options else ""),
        )
        filename = csv_filename(study, filename)
        return FileResponse(
            tmp, as_attachment=True, filename=filename, content_type=CONTENT_TYPE
        )


class StudyChildrenDictCSV(CanViewStudyResponsesMixin, View):
    """
    Hitting this URL downloads a data dictionary in CSV format for the summary of children who participated.
    Does not depend on actual response data.
    TODO: separate from response data mixin
    """

    def build_child_dict_csv(self):
        """
        Builds CSV file contents for data dictionary for overview of all child participants
        """

        all_descriptions = [
            {"column": col.id, "description": col.description}
            for col in RESPONSE_COLUMNS
            if col.id in CHILD_CSV_HEADERS
        ]
        output, writer = csv_dict_output_and_writer(["column", "description"])
        writer.writerows(all_descriptions)
        return output.getvalue()

    def get(self, request, *args, **kwargs):
        study = self.study
        cleaned_data = self.build_child_dict_csv()
        filename = csv_filename(study, "all-children-dict")
        response = HttpResponse(cleaned_data, content_type=CONTENT_TYPE)
        set_content_disposition(response, filename)
        return response


class StudyResponsesFrameDataPsychDS(ResponseDownloadMixin, generic.list.ListView):
    """Hitting this URL downloads a ZIP file in Psych-DS formatting with frame data from one response per file in CSV format"""

    def render_to_response(self, context, **response_kwargs):
        paginator = context["paginator"]
        study = self.study
        truncate_uuids = self.request.GET.get("full_uuids") is None
        study_uuid = study.uuid.hex[:8] if truncate_uuids else study.uuid.hex

        if study.study_type.is_external:
            messages.error(
                self.request, "Frame data is not available for External Studies."
            )

            return study_responses_all(study)

        # build dict with contextual infomation about the study/lab/user
        metadata_json = build_metadata_object(study)
        # get mapping of column names to column descriptions
        descriptions = {col.id: col.description for col in RESPONSE_COLUMNS}
        descriptions.update(FRAME_DATA_HEADER_DESCRIPTIONS)
        # gets data necessary for building response overview file
        session_list, header_options, header_list = get_study_responses_csv(
            self, paginator, study
        )
        tmp_overview = write_overview_to_temp_file(session_list, header_list)
        # gets data necessary for building child overview file
        child_session_list, child_header_list = get_child_overview_csv(
            paginator, study, header_options
        )
        tmp_child_overview = write_overview_to_temp_file(
            child_session_list, child_header_list
        )
        # builds "all response" json download
        all_response_filename = "all_responses{}.json".format(
            ("_identifiable" if IDENTIFIABLE_DATA_HEADERS & header_options else ""),
        )
        tmp_all_response = tempfile.NamedTemporaryFile(delete=False, suffix=".json")

        try:
            with open(tmp_all_response.name, "w", encoding="utf-8") as f:
                for page_num in paginator.page_range:
                    f.write(make_chunk(paginator, page_num, header_options))

            response = build_zip_for_psychds(
                paginator,
                study,
                header_options,
                study_uuid,
                truncate_uuids,
                tmp_overview,
                tmp_child_overview,
                metadata_json,
                all_response_filename,
                all_response_json_path=tmp_all_response.name,
                descriptions=descriptions,
                header_list=header_list,
            )
        finally:
            os.unlink(tmp_all_response.name)
            os.unlink(tmp_overview)
            os.unlink(tmp_child_overview)

        return response


class StudyResponsesFrameDataCSV(ResponseDownloadMixin, generic.list.ListView):
    """Hitting this URL downloads a ZIP file with frame data from one response per file in CSV format"""

    # TODO: with large files / many responses generation can take a while. Should generate asynchronously along
    # with the data dict.
    def render_to_response(self, context, **response_kwargs):
        paginator = context["paginator"]
        study = self.study

        if study.study_type.is_external:
            messages.error(
                self.request, "Frame data is not available for External Studies."
            )

            return study_responses_all(study)

        zipped_file = tempfile.NamedTemporaryFile(suffix=".zip")
        with zipfile.ZipFile(zipped_file, "w", zipfile.ZIP_DEFLATED) as zipped:
            for page_num in paginator.page_range:
                page_of_responses = paginator.page(page_num)
                for resp in page_of_responses:
                    data = build_single_response_framedata_csv(resp)
                    filename = csv_filename(study, resp.uuid, "frames")
                    zipped.writestr(filename, data)

        zipped_file.seek(0)
        response = FileResponse(
            zipped_file,
            as_attachment=True,
            filename="{}_framedata_per_session.zip".format(
                study_name_for_files(study.name)
            ),
        )

        return response


class StudyResponsesFrameDataDictCSV(ResponseDownloadMixin, View):
    """
    Hitting this URL queues creation of a template data dictionary for frame-level data in CSV format.
    The file is put on GCP and a link is emailed to the user.
    """

    def get(self, request, *args, **kwargs):
        study = self.study

        if study.study_type.is_external:
            messages.error(
                request, "Frame data dictionary is not available for external studies"
            )
        else:
            filename = "{}_{}_{}".format(
                study_name_for_files(study.name), study.uuid, "all-frames-dict"
            )

            build_framedata_dict.delay(filename, study.uuid, self.request.user.uuid)
            messages.success(
                request,
                f"A frame data dictionary for {study.name} is being generated. You will be emailed a link when it's completed.",
            )

        return study_responses_all(study)


class StudyDemographics(
    CanViewStudyResponsesMixin, SingleObjectFetchProtocol[Study], generic.DetailView
):
    """
    StudyDemographics view shows participant demographic snapshots associated
    with each response to the study
    """

    template_name = "studies/study_demographics.html"
    queryset = Study.objects.all()

    def get_context_data(self, **kwargs):
        """
        Adds information for displaying how many and which types of responses are available.
        """
        context = super().get_context_data(**kwargs)
        study = self.study
        context["n_responses"] = (
            context["study"].responses_for_researcher(self.request.user).count()
        )
        context["can_view_regular_responses"] = self.request.user.has_study_perms(
            StudyPermission.READ_STUDY_RESPONSE_DATA, context["study"]
        )
        context["can_view_preview_responses"] = self.request.user.has_study_perms(
            StudyPermission.READ_STUDY_PREVIEW_DATA, context["study"]
        )
        preview_only = not self.request.user.has_study_perms(
            StudyPermission.CODE_STUDY_CONSENT, study
        )
        if study.study_type.is_external:
            context["summary_statistics"] = get_summary_statistics_external(
                study, preview_only
            )
            context["response_type_counts"] = get_response_type_counts_external(study)
        else:
            context["summary_statistics"] = get_consent_statistics(
                study.id, preview_only
            )
            context["response_type_counts"] = get_response_type_counts(study)
        return context


class StudyDemographicsJSON(DemographicDownloadMixin, generic.list.ListView):
    """
    Hitting this URL downloads all participant demographics in JSON format.
    """

    def render_to_response(self, context, **response_kwargs):
        study = self.study
        header_options = self.request.GET.getlist("demo_options")

        paginator = context["paginator"]

        def json_generator():
            yield "[\n"
            first = True
            for page_num in paginator.page_range:
                for resp in paginator.page(page_num):
                    if not first:
                        yield ",\n"
                    yield json.dumps(
                        construct_response_dictionary(
                            resp,
                            DEMOGRAPHIC_COLUMNS,
                            header_options,
                            include_exp_data=False,
                        ),
                        indent="\t",
                        default=str,
                    )
                    first = False
            yield "\n]"

        filename = "{}_{}.json".format(
            study_name_for_files(study.name), "all-demographic-snapshots"
        )
        response = StreamingHttpResponse(json_generator(), content_type="text/json")
        set_content_disposition(response, filename)
        return response


class StudyDemographicsCSV(DemographicDownloadMixin, generic.list.ListView):
    """
    Hitting this URL downloads all participant demographics in CSV format.
    """

    def render_to_response(self, context, **response_kwargs):
        study = self.study
        paginator = context["paginator"]
        header_options = set(self.request.GET.getlist("demo_options"))

        headers_for_download = get_demographic_headers(header_options)
        tmp = tempfile.NamedTemporaryFile(suffix=".csv")
        text_wrapper = io.TextIOWrapper(tmp, encoding="utf-8", newline="")
        writer = csv.DictWriter(
            text_wrapper,
            quoting=csv.QUOTE_NONNUMERIC,
            fieldnames=headers_for_download,
            restval="",
            extrasaction="ignore",
        )
        writer.writeheader()
        for page_num in paginator.page_range:
            for resp in paginator.page(page_num):
                writer.writerow(
                    {col.id: col.extractor(resp) for col in DEMOGRAPHIC_COLUMNS}
                )
        text_wrapper.flush()
        text_wrapper.detach()
        tmp.seek(0)

        filename = csv_filename(study, "all-demographic-snapshots")
        return FileResponse(
            tmp, as_attachment=True, filename=filename, content_type=CONTENT_TYPE
        )


class StudyDemographicsDictCSV(DemographicDownloadMixin, generic.list.ListView):
    """
    Hitting this URL downloads a data dictionary for participant demographics in in CSV format.
    Does not depend on any actual data.
    """

    def render_to_response(self, context, **response_kwargs):
        header_options = set(self.request.GET.getlist("demo_options"))
        headers_for_download = get_demographic_headers(header_options)

        all_descriptions = [
            {"column": col.id, "description": col.description}
            for col in DEMOGRAPHIC_COLUMNS
            if col.id in headers_for_download
        ]
        output, writer = csv_dict_output_and_writer(["column", "description"])
        writer.writerows(all_descriptions)
        cleaned_data = output.getvalue()

        filename = csv_filename(self.study, "all-demographic-snapshots-dict")
        response = HttpResponse(cleaned_data, content_type=CONTENT_TYPE)
        set_content_disposition(response, filename)
        return response


class StudyCollisionCheck(ResponseDownloadMixin, View):
    """
    Hitting this URL checks for collisions among all child and account hashed IDs, and returns a string describing
    any collisions (empty string if none).
    """

    def get(self, request, *args, **kwargs):
        study = self.study
        responses = (
            study.consented_responses.order_by("id")
            .select_related("child", "child__user", "study")
            .values(
                "uuid",
                "child__uuid",
                "child__user__uuid",
                "study__uuid",
                "study__salt",
                "study__hash_digits",
            )
        )
        child_dict = {}
        account_dict = {}
        collision_text = ""
        # Note: could also just check number of unique global vs. hashed IDs in full dataset;
        # only checking one-by-one for more informative output.

        paginator = Paginator(responses, RESPONSE_PAGE_SIZE)
        for page_num in paginator.page_range:
            page_of_responses = paginator.page(page_num)
            for resp in page_of_responses:
                participant_hashed_id = hash_participant_id(resp)
                participant_global_id = resp["child__user__uuid"]
                child_hashed_id = hash_child_id(resp)
                child_global_id = resp["child__uuid"]

                if participant_hashed_id in account_dict:
                    if participant_global_id != account_dict[participant_hashed_id]:
                        collision_text += "Participant hashed ID {} ({}, {})\n".format(
                            participant_hashed_id,
                            account_dict[participant_hashed_id],
                            participant_global_id,
                        )
                else:
                    account_dict[participant_hashed_id] = participant_global_id

                if child_hashed_id in child_dict:
                    if child_global_id != child_dict[child_hashed_id]:
                        collision_text += "Child hashed ID {} ({}, {})<br>".format(
                            child_hashed_id,
                            child_dict[child_hashed_id],
                            child_global_id,
                        )
                else:
                    child_dict[child_hashed_id] = child_global_id
        return JsonResponse({"collisions": collision_text})


class StudyAttachments(CanViewStudyResponsesMixin, generic.ListView):
    """
    StudyAttachments View shows video attachments for the study
    """

    template_name = "studies/study_attachments.html"
    model = Video
    paginate_by = 100

    def get_ordering(self):
        return self.request.GET.get("sort", "-created_at") or "-created_at"

    def get_queryset(self):
        """Fetches all consented videos this user has access to.

        Returns:
            QuerySet: all videos from this study where response has been marked as
            consented and response is of a type (preview/actual data) that user can view

        Todo:
            * use a helper (e.g. in queries) select_videos_for_user to fetch the
            appropriate videos here and in build_zipfile_of_videos - deferring for the moment
            to work out dependencies.
        """
        study = self.study
        videos = study.videos_for_consented_responses
        if not self.request.user.has_study_perms(
            StudyPermission.READ_STUDY_RESPONSE_DATA, study
        ):
            videos = videos.filter(response__is_preview=True)
        if not self.request.user.has_study_perms(
            StudyPermission.READ_STUDY_PREVIEW_DATA, study
        ):
            videos = videos.filter(response__is_preview=False)
        match = self.request.GET.get("match", "")
        if match:
            videos = videos.filter(full_name__icontains=match)
        return videos.order_by(self.get_ordering())

    def get_context_data(self, **kwargs):
        """
        In addition to the study, adds several items to the context dictionary.  Study results
        are paginated.
        """
        context = super().get_context_data(**kwargs)

        context["match"] = self.request.GET.get("match", "")
        context["sort"] = self.request.GET.get("sort", "")
        context["study"] = self.study

        return context

    def post(self, request, *args, **kwargs):
        """
        Downloads study video
        """
        match = self.request.GET.get("match", "")
        study = self.study

        if self.request.POST.get("all-attachments"):
            build_zipfile_of_videos.delay(
                f"{study.uuid}_videos",
                study.uuid,
                match,
                self.request.user.uuid,
                consent_only=False,
            )
            messages.success(
                request,
                f"An archive of videos for {study.name} is being generated. You will be emailed a link when it's completed.",
            )

        if self.request.POST.get("all-consent-videos"):
            build_zipfile_of_videos.delay(
                f"{study.uuid}_consent_videos",
                study.uuid,
                match,
                self.request.user.uuid,
                consent_only=True,
            )
            messages.success(
                request,
                f"An archive of consent videos for {study.name} is being generated. You will be emailed a link when it's completed.",
            )

        return HttpResponseRedirect(
            reverse("exp:study-attachments", kwargs=self.kwargs)
        )


DEMOGRAPHICS_README_STR = """
    Each response is associated with a demographic data snapshot that captures the state of the participant's demographic survey at the time of the response. You may use this data to check on demographics of your study population, for instance to check how representative your sample is with respect to parental education, and you may report your findings in aggregate.

    Important: To reduce re-identification risks to participants, we don't automatically include demographic data in this download. You can download the demographics data and place it in this subfolder if you need it, but be cautious when sharing data. This data must never be published in conjunction with study video such that it would be possible to link the two - e.g., to determine that the person pictured has an approximate family income of $50K or lives in Iowa. At minimum, this likely means redacting all response and participant identifiers from the downloaded demographic file if publishing raw data.
"""

PSYCHDS_README_STR = """# {study_title}

Data and materials were downloaded from {study_url} on {download_date}. 

## Description

(If you like, you can delete the rest of this file and replace it with a README that describes your specific project and what is contained in this folder!)

This download is structured as a template project folder for your study, {study_title}.  In addition to the data files, it includes the materials used to collect this data (e.g. study ad, study protocol), in the versions that were present when this data was downloaded. All of the data tables that are available from your CHS "All Responses" page (e.g. Frame data, Response overview) are included in this download. 

The `data/` subfolder is organized using Psych-DS, an open source data standard that helps researchers in the behavioral sciences to organize their datasets in a consistent and informative way. You can learn more about Psych-DS by checking out the [documentation](https://psychds-docs.readthedocs.io/en/latest/). However, you don't need to know anything specific about Psych-DS to use this dataset - it still contains regular CSV tabular data files. 

## Contents

Here is a diagram of the directory structure in the folder you have just downloaded: 

```
[STUDY NAME]--[psych-ds]/
      materials/
      data/
           overview/ 
           framedata-per-response/
           raw/
      dataset_description.json
      README.md
      
```

### Materials folder

This folder contains files that represent details about how the study was conducted, which should allow you to reproduce a new version of the CHS study you ran from scratch.

`materials/study_ad_info.json` - A file containing details about the advertisement and recruitment details used to advertise the study on CHS, as of the day this data was downloaded. This information is available whether you ran an internal (Lookit experiment runner) study or an external study. 

If you ran an internal study, you will also have *one* of the following files, depending on whether or not you used the protocol generator:

`materials/study_protocol.json` A file containing the full JSON protocol for your study design.

`materials/study_protocol_generator.js` A file containing the javascript function for generating a study protocol for each participant.

### Data folder

Following the Psych-DS format, the data folder contains only CSV files, except for inside the `raw/` sub-directory.  If you need them, the demographic data table and video files can be downloaded from their respective tabs on your Study Responses page and manually added to this directory.

Note: by default, all uuids used in filenames are truncated, using the first 8 characters of the standard uuids.

#### `overview/`

This subfolder contains two files, one that has one row per response ("Response overview", in the older download system), and one that has one row per child ("Child data"). Both of these files will include whichever of the optional columns indicated by checkboxes you selected.  If you asked for identifiable information (e.g. birth dates, parent's first name), the file names will indicate this. 

So all together, you will see two files, either:

```
overview/
      study-1111aaaa_all-responses_identifiable-true_data.csv
      study-1111aaaa_all-children_identifiable-true_data.csv
```

or:

```
overview/
      study-1111aaaa_all-responses_data.csv
      study-1111aaaa_all-children_data.csv
```

Remember, even if you didn't check any of the boxes for data that CHS knows are identifying, it is up to you to know whether you asked for any other identifying or private information in the rest of your study! 

#### `framedata-per-response`

This subfolder contains frame-by-frame data files for each individual response. The contents of these files are identical to the output of the "frame data" download option.
Additionally, for each data file, there is one "metadata sidecar" file with the same name and a .json extension. These files serve a similar function to the dataset_description.json file, but they include metadata pertaining only to their corresponding data file.

```
framedata-per-response/
      study-1111aaaa_response-2b2b2b2b_data.csv
      study-1111aaaa_response-2b2b2b2b_data.json
      study-1111aaaa_response-3c3c3c3c_data.csv
      study-1111aaaa_response-3c3c3c3c_data.json
      study-1111aaaa_response-4d4d4d4d_data.csv
      study-1111aaaa_response-4d4d4d4d_data.json
      etc...
```

#### `raw`

This folder contains the raw JSON file from the "All response data" download, which includes every piece of available information about every single response in your dataset, in its original format.

It also includes a placeholder folder where you can put your video files (the other kind of non-CSV data from CHS projects.)  We don't include the videos themselves in the data download in order to keep the size manageable and to avoid sharing this more sensitive data unless you specifically need it. 

So on download, the `raw/` folder will look like this: 

```
raw/
      all-responses-identifiable.json
      video/
            README.md                  <- A simple placeholder text file
```

Separately, you can download your video files and drag them into this folder, i.e.:

```
raw/
      all-responses-identifiable.json
      video/
            README.md
            videoStream_[long-uuid-1]_xx-[framename]_[long-uuid]_xxx.mp4
            videoStream_[long-uuid-2]_yy-[framename]_[long-uuid]_yyy.mp4
            etc...
```

Be careful when sharing datasets in cases where videos (or other identifiable information) should not be included!

### README.md and dataset_description.json 

You are reading the `README.md` file right now! It is a text file with some special formatting to make it a bit easier to read. Including a README file in your project folder is a helpful way to share information about the project with your collaborators (or yourself, for a year from now when you've forgotten what's going on!)

The file named `dataset_description.json` is part of the Psych-DS standard. 

Just like the JSON files you use to create a Lookit internal (experiment runner) study, this is a text file that is structured to be (relatively) easy for both humans and machines to read. It contains metadata about your study, including the name, creator, contact information, and a data dictionary with definitions for all the variables that CHS creates.  

You can open this file in any text editor and add definitions for the variables you created as part of your study protocol (internal studies only).

You can check out the [Psych-DS documentation](https://psychds-docs.readthedocs.io/en/latest/) to learn more about how to keep your data clearly organized and easy for yourself and others to understand! Psych-DS is designed for researchers who may want to share some, but not all, of the data from a scientific project. We hope you will find it useful!
"""

VIDEOS_README_STR = """
    Place all response videos in this folder, but be careful when sharing datasets in cases where videos should not be included.

-----

This folder is included as a placeholder for the participant videos you download from Children Helping Science. You can download and place all response videos in this folder, but be careful when sharing datasets in cases where videos (or other identifiable information) should not be included.
"""

PSYCHDS_IGNORE_STR = """
data/raw/*
data/demographic/README.md
"""
