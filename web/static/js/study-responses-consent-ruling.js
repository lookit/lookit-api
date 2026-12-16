const RESET = "reset",
    CONSENT_PENDING = "pending",
    CONSENT_APPROVAL = "accepted",
    CONSENT_REJECTION = "rejected",
    RESPONSE_KEY_VALUE_STORE = JSON.parse(document.querySelector("#response-key-value-store").innerText),
    COMMENTS_CACHE = {};

$(document).ready(function () {
    /*
     Initialize important elements. $-prepended elements indicate jQuery element.
     */
    // Element Members.
    const $videoElement = $("#video-under-consideration"),
        $videoSource = $videoElement.find("source"),
        $videoManager = $("#video-manager"),
        $videoPreviousButton = $videoManager.find("#nav-video-previous"),
        $videoNextButton = $videoManager.find("#nav-video-next"),
        $currentVideoInfo = $("#current-video-information"),
        $currentSurveyConsentInfo = $("#current-survey-consent-information"),
        $responseComments = $("#response-commentary"),
        $responseStatusFilter = $("#response-status-filters"),
        $listOfResponses = $("#list-of-responses"),
        $consentRulingForm = $("#consent-ruling-form"),
        $approvalsCountBadge = $(".approvals-count"),
        $rejectionsCountBadge = $(".rejections-count"),
        $pendingCountBadge = $(".pending-count"),
        $commentsHiddenInput = $consentRulingForm.find("input[name='comments']"),
        $resetChoicesButton = $consentRulingForm.find("#reset-choices"),
        $responseDataSection = $("#response-info-container"),
        $generalCells = $responseDataSection.find("table#general td[data-field]"),
        $participantRow = $responseDataSection.find("table#participant tbody tr"),
        $childRow = $responseDataSection.find("table#child tbody tr");

    // Lazily initialized closures (mutable members).
    let currentlyConsideredVideos,
        currentVideoListIndex,
        numberedVideoButtons,
        $currentlySelectedResponse; // jQuery container for response li.

    /*
     Call functions to set components to initial state.
    */
    applyFilterParametersToResponseList(CONSENT_PENDING);
    $('[data-toggle="tooltip"]').tooltip();

    applyFilterParametersToResponseList($responseStatusFilter.val());

    /*
     "Controller methods" - using closures to mimic class-like behavior.
     */
    function updateBadges() {
        $approvalsCountBadge.text($(`.consent-ruling[name=${CONSENT_APPROVAL}]`).length);
        $rejectionsCountBadge.text($(`.consent-ruling[name=${CONSENT_REJECTION}]`).length);
        $pendingCountBadge.text($(`.consent-ruling[name=${CONSENT_PENDING}]`).length);
    }

    function saveComments() {
        let currentText = $responseComments.val();
        if (currentText && $currentlySelectedResponse) {
            COMMENTS_CACHE[$currentlySelectedResponse.data("id")] = $responseComments.val();
        }
    }

    function retrieveComments() {
        $responseComments.val(COMMENTS_CACHE[$currentlySelectedResponse.data("id")] || "");
    }

    function applyFilterParametersToResponseList(stateToToggle) {
        let $responseOptions = $listOfResponses.find(".response-option"),
            $toShow = $responseOptions.filter(`.${stateToToggle}`),
            $toHide = $responseOptions.not(`.${stateToToggle}`);

        $toShow.show();
        $toHide.hide();

        // Start out with no response selected
        $currentVideoInfo.text("Please select a response from the list on the left.");
        $currentVideoInfo.parent().removeClass("bg-danger bg-warning");
        $videoElement.css("visibility", "hidden");
        $responseComments.addClass("d-none");
        $currentSurveyConsentInfo.addClass("d-none");
    }

    function handleRulingActions($button, $responseListItem, responseData) {
        let responseId = responseData["id"],
            responseRulingHiddenInputId = "consent-ruling-" + responseId,
            hiddenInputAttrs = { id: responseRulingHiddenInputId, type: "hidden" },
            $hiddenInput = $consentRulingForm.find("#" + responseRulingHiddenInputId),
            $optionList = $button.closest("ul"),
            $resetButton = $optionList.find(".consent-judgment[data-action=reset]"),
            $responseActor = $optionList.siblings("button"),
            action = $button.data("action");

        // First, change the UI signaling in the pending list.
        switch (action) {
            case RESET:
                $responseListItem.removeClass(
                    "list-group-item-danger list-group-item-success list-group-item-warning");
                // if already pending, just break out early after updating badges.
                $hiddenInput.remove();
                $resetButton.hide();
                // Gross but whatever - jquery's .text() blows out the other sibling DOM.
                $responseActor.contents()[0].textContent = responseData["originalStatus"] + " ";
                updateBadges();
                return;
            case CONSENT_APPROVAL:
                $responseListItem.removeClass("list-group-item-danger list-group-item-warning");
                $responseListItem.addClass("list-group-item-success");
                hiddenInputAttrs["name"] = CONSENT_APPROVAL;
                break;
            case CONSENT_REJECTION:
                $responseListItem.removeClass("list-group-item-success list-group-item-warning");
                $responseListItem.addClass("list-group-item-danger");
                hiddenInputAttrs["name"] = CONSENT_REJECTION;
                break;
            case CONSENT_PENDING:
                $responseListItem.removeClass("list-group-item-danger list-group-item-success");
                $responseListItem.addClass("list-group-item-warning");
                hiddenInputAttrs["name"] = CONSENT_PENDING;
                break;
        }

        // Now, either change or add the hidden form input.
        if ($hiddenInput.length) {
            $hiddenInput.attr("name", hiddenInputAttrs["name"]);
        } else {  // If it's not there, create a new one...
            hiddenInputAttrs["value"] = responseId;
            $consentRulingForm.append($("<input />", hiddenInputAttrs).addClass("consent-ruling"));
        }

        // ... Finally, update the UI with whatever approval state was changed.
        $resetButton.show();
        $responseActor.contents()[0].textContent = action + " ";
        updateBadges();
    }


    function updateVideoContainer(responseData) {
        // 1) Clear the current container
        $videoPreviousButton.nextUntil($videoNextButton).remove();
        $currentSurveyConsentInfo.parent().removeClass("bg-warning");
        $currentVideoInfo.text("Loading...");

        currentlyConsideredVideos = responseData["videos"];
        currentVideoListIndex = 0;

        // 2) Reset video buttons.
        numberedVideoButtons = []; // Empty out current set of buttons.
        currentlyConsideredVideos.forEach((videoObject, index) => {
            videoObject["pointer"] = index;
            let $numberedVideoButton = $("<li></li>").data(videoObject);
            $numberedVideoButton.append(
                $('<a class="page-link" ></a>').text(index + 1)
            );
            numberedVideoButtons.push($numberedVideoButton);
        });
        $videoPreviousButton.after(numberedVideoButtons);

        if (currentlyConsideredVideos.length) { // Auto-set first video.
            let awsUrl = currentlyConsideredVideos[0]["aws_url"];
            $videoElement.css("visibility", "visible");
            $videoSource.attr("src", awsUrl);
            numberedVideoButtons[0].addClass("active");
            $videoElement.trigger("load").trigger("play");
        } else {
            $videoElement.css("visibility", "hidden");
            $currentVideoInfo.html("<strong>No video found for this response.</strong><br>Please allow 1-2 days for videos to appear before rejecting consent.");
            $currentVideoInfo.parent().addClass("bg-warning");
        }
    }

    function updateResponseDataSection(responseData) {
        let details = responseData["details"];

        // Each response field has its own cell. The pass/fail fields are colored to match the
        // Response Tallied Status box on the Individual Responses page.
        const general = details["general"],
            eligibility = general["eligibility"],
            tally = general["tally_if_accepted"],
            passes = {
                completed: general["completed"] === true,
                eligibility: !eligibility.some((el) => el.includes("_")),
                withdrawn: general["withdrawn"] !== true,
                is_preview: general["is_preview"] !== true,
            };
        if (tally) {
            passes.tally_if_accepted = tally["tallied"];
        }
        $generalCells.each(function () {
            const $cell = $(this),
                field = $cell.data("field");
            let value = general[field];
            if (field === "tally_if_accepted") {
                value = (tally["tallied"] ? "Tallied" : "Not tallied") +
                    (tally["reason"] ? ` (${tally["reason"]})` : "");
            } else if (field === "eligibility") {
                value = eligibility.length ? eligibility.join(", ") : "Eligible";
            } else if (typeof value === "boolean") {
                value = value ? "True" : "False";
            }
            $cell.text(value);
            if (field in passes) {
                $cell.toggleClass("list-group-item-success", passes[field]);
                $cell.toggleClass("list-group-item-danger", !passes[field]);
            }
        });

        $participantRow.empty();
        $participantRow.append(Array.from(Object.values(details["participant"]), val => $(`<td>${val}</td>`)));
        $participantRow.append($("<td></td>"));  // Keeps the six-column grid shared with the child table.

        $childRow.empty();
        $childRow.append(Array.from(Object.values(details["child"]), val => $(`<td>${val}</td>`)));
    }

    function updateSurveyConsentFlag(responseElement) {

        // Show a survey-consent message if this response has a survey-consent frame
        if (responseElement.find('#survey-consent-msg').length > 0) {
            $currentSurveyConsentInfo.parent().addClass("bg-warning");
            $currentSurveyConsentInfo.removeClass("d-none");
        } else {
            // Hide the survey-consent message
            $currentSurveyConsentInfo.addClass("d-none");
        }
    }

    /*
     EVENT LISTENERS.
     XXX: Lots of manual event delegation, to account for constantly-updating elements.
     */
    $responseStatusFilter.on("change", function (event) {
        applyFilterParametersToResponseList($responseStatusFilter.val());
    });

    $listOfResponses.on("click", ".response-option", function (event) {

        // UI Signal - we're paying attention to this video.
        if ($currentlySelectedResponse) { // If we've got something, deselect it.
            $currentlySelectedResponse.removeClass("active");
            $videoElement.trigger("pause");
        }

        // Keep these in order for now, figure out a clean way to factor this out later.
        saveComments();
        $currentlySelectedResponse = $(this);
        retrieveComments();
        $responseComments.removeClass("d-none");

        $currentlySelectedResponse.addClass("active");

        let $target = $(event.target);
        let responseData = $currentlySelectedResponse.data();

        // If it's consent or approval, deal with it.
        if ($target.is(".dropdown-menu .consent-judgment")) {
            handleRulingActions($target, $currentlySelectedResponse, responseData);
        } else { // Update the video container with nav buttons.
            let responseObjects = RESPONSE_KEY_VALUE_STORE[responseData["id"]];
            updateVideoContainer(responseObjects);
            updateResponseDataSection(responseObjects);
            updateSurveyConsentFlag($currentlySelectedResponse);
        }
    });

    $videoManager.on("click", "li", function (event) {
        // Early exit if there's less than two videos.
        if (!currentlyConsideredVideos || currentlyConsideredVideos.length < 2) {
            return;
        }

        // Otherwise, get started.
        let $videoNavButton = $(this),
            navId = $videoNavButton.attr("id"),
            length = currentlyConsideredVideos.length,
            videoData, awsUrl;

        numberedVideoButtons.forEach($button => $button.removeClass("active"));

        if (navId === "nav-video-previous") {
            currentVideoListIndex -= 1;
            currentVideoListIndex %= length; // rotate backward,
            videoData = currentlyConsideredVideos[currentVideoListIndex];
        } else if (navId === "nav-video-next") {
            currentVideoListIndex += 1;
            currentVideoListIndex %= length; // rotate forward,
            videoData = currentlyConsideredVideos[currentVideoListIndex];
        } else {
            videoData = $videoNavButton.data(); // or get the actual index from the element data.
            currentVideoListIndex = videoData["pointer"];
        }

        // Mark currently active video.
        numberedVideoButtons[currentVideoListIndex].addClass("active");

        awsUrl = videoData["aws_url"];
        $videoSource.attr("src", awsUrl);
        $videoElement.trigger("load").trigger("play");
    });

    $consentRulingForm.submit(function (event) {
        // Create comments JSON and append to form.
        saveComments();
        $commentsHiddenInput.val(JSON.stringify(COMMENTS_CACHE));
    });

    $resetChoicesButton.on("click", function () {
        $listOfResponses.find(".response-option").removeClass(
            "list-group-item-danger list-group-item-success list-group-item-warning");
        $consentRulingForm.find("input.consent-ruling").remove();
        updateBadges();
    });

    $videoSource.on("error", function (event) {
        if ($videoSource.attr("src").length) {
            $currentVideoInfo.text("The video is not loading; the link probably timed out. Try refreshing this page.");
            $currentVideoInfo.parent().addClass("bg-danger")
        } else {
            $currentVideoInfo.text("Please select a response from the list on the left.");
        }
    });

    $videoElement.on("canplay", function () {
        let currentVideo = currentlyConsideredVideos[currentVideoListIndex],
            timeString = new Date(parseInt(currentVideo["filename"].split("_")[4])).toLocaleString();
        $currentVideoInfo.text("Processed: " + timeString);
        // Remove the danger/warning class on the parent div, unless this response has a survey-consent frame warning
        let responseElement = $('.response-option.active');
        if (responseElement && responseElement.find('#survey-consent-msg').length == 0) {
            $currentVideoInfo.parent().removeClass("bg-danger bg-warning");
        }
    });
});
