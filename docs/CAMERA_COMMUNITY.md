# Community camera characterizations

This optional feature is independent of eclipse execution and the ZIP-based
application update mechanism. It does not update the application via GitHub.

## Operator workflow

Stop all RIGs and wait for characterization and validation to finish.
Open **System → Camera characterization → Share camera characterization**,
then **Refresh saved references**, select a saved model and **Export ZIP**.
A connected camera is not required. The ZIP can be transferred offline.

The contribution is a review-only schema, not a production profile. It carries
portable camera commands, available functional GET/SET evidence, and a timing
contract where available. For legacy USB profiles, the matching separate
camera_timing document is shared as usb_legacy_timing, including saved numerical
raw measurements, trial samples and measurement status where available. This
does not upgrade the old measurements to contract v3 or imply a fresh physical
validation. Free-text trial reasons and descriptions are omitted. Modern USB
persistent profiles retain the timing law, not every original RAW timing sample;
a functional enrichment does not constitute a new timing measurement. Sony Wi-Fi includes original SDK timing observations
from which the timing contract and cell budgets are recalculated. A readable
matching physical Sony reference check may be included as a reported PASS/FAIL
and capture count, without its physical identity. USB validation reports are not
exported because the existing report does not cryptographically bind the report
to this exact portable profile. No RAW images, logs, serial numbers, MAC addresses,
IP addresses, credentials or registered camera aliases are intended for export.
Unrecognized or non-portable fields are omitted or rejected. Inspect the ZIP before sharing.

### Optional GitHub submission

SolarTrigger ships with its registered public OAuth App client ID and Device
Flow enabled. No per-installation configuration is required. The maintainer
may override the public client ID (for a different registered OAuth App with
**Enable Device Flow**) in the portal's systemd configuration, for example:

    sudo systemctl edit solareclipse.service

    [Service]
    Environment="SOLARTRIGGER_GITHUB_CLIENT_ID=YOUR_PUBLIC_CLIENT_ID"

Set the environment variable to an empty value to disable GitHub submission
while keeping local ZIP export. Reload and restart the portal while idle.
The share list reports whether submission is configured, not whether GitHub is
reachable; no network request is made until the operator explicitly initiates
a contribution. No OAuth client secret, shared access
token or GitHub password belongs on the Pi. The client ID is not a secret.
The GitHub repository must permit issue creation. The Pi needs internet via
Ethernet; otherwise use the offline ZIP.

Select **Contribute to GitHub**, confirm publication, open the GitHub authorization
page and enter the displayed device code. GitHub may require login or 2FA on its
own site. OAuth device flow for this OAuth App requests public_repo, which is
broader than issue-only access; an operator who does not wish to grant that scope
should use the offline export instead. Revoke the grant from GitHub after use
if desired. The access token is used for one issue creation request, never
stored or returned to the browser. The issue is public and the GitHub account
name is visible. No automatic retry occurs after an uncertain submission;
check repository issues before resubmitting. Large contributions that exceed
GitHub's issue body budget must be shared as ZIP files instead.

GitHub documentation:
https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps#device-flow
https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps

## Maintainer workflow

Save the issue body as a text file or obtain the ZIP from the contributor.
On the development machine:

    python3 tools/camera_community_validate.py contribution.zip
    python3 tools/camera_community_validate.py issue-body.txt --stage /tmp/solartrigger-camera-review
    python3 tools/camera_community_validate.py another.zip --against previous.zip

The tool checks the bounded archive, schema, privacy allowlists and canonical
measurement digest, recalculates Sony budgets, validates the portable USB
profile and compares against existing shipped references and staged contributions.
A duplicate is identified by the measurement digest, not by ZIP compression or
application version. A different measurement or model remains REVIEW_REQUIRED.
A reported check is not independent proof of a physical test. There is no
automatic merge, publishing, profile installation or physical admission.

The maintainer must review the data, resolve discrepancies, reproduce the
characterization if necessary and add approved model data through the existing
reference/profile development and review process. Each physical Sony camera
still needs its normal validation. A community contribution cannot authorize
capture or bypass any existing preflight, characterization or timing guard.
