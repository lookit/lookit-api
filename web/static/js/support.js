const locationSelect = document.querySelector('#donation-location');
const locationPrompt = document.querySelector('#donation-location-prompt');
const mitDonation = document.querySelector('#donation-mit');

function showDonationOption() {
    // Every location donates through MIT for now. Once SFT can take
    // donations directly, the states where that's allowed will get their own option here.
    const hasLocation = locationSelect.value !== "";
    locationPrompt.hidden = hasLocation;
    mitDonation.hidden = !hasLocation;
}

locationSelect.addEventListener('change', showDonationOption);
// The browser may restore a previous selection when navigating back to this page.
showDonationOption();
