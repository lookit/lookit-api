$(document).ready(function () {
    $("#save-button").click(function () {
        // Check the form before asking for confirmation. Otherwise the browser's
        // "required field" check only runs from the modal's Save button, where its
        // message is hidden behind the modal.
        const form = document.getElementById("study-details-form");
        if (!form.checkValidity()) {
            form.reportValidity();
            return;
        }
        bootstrap.Modal.getOrCreateInstance(document.getElementById("save-study-confirmation")).show();
    });
});
