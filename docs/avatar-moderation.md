# Avatar moderation rollout and operator runbook

## Roll out

Deploy the API before Admin. Both services create the same additive `avatar_moderation_events` and `avatar_report_snapshots` tables and must share the database, public R2 bucket and managed URL aliases. The live Android app can use its existing upload and profile-update endpoints. For a moderated submission, `POST /api/user/updateInfo` returns the existing public avatar plus `avatar_review_status: "pending"`; a replayable system chat also tells the user about the review. No Play Store update is required for the moderation gate.

Use isolated release builds that exclude unrelated work in progress. After deployment, exercise the full workflow with a test account and a safe test image. On a production account whose avatar has already been replaced with the default, use **头像处置 → 复审下一次上传** to enroll the account without sending a duplicate removal notice. If the user already changed it, inspect the new image before taking any action.

## Handle an incident

- A staff discovery does not need a report. Find the user by ID in **用户管理 → 头像处置**, verify the current avatar, then select a reason and confirm removal. A report can also link to an action from **用户举报**, but only if its stored server-side avatar version still matches. Reports made before rollout or for users without a photo don't authorize a versioned take-down. Never use a general report as proof that a photo is in violation.
- A first confirmed violation defaults to removal with no lockout. The app shows a default avatar and sends a replayable system message. For repeats, choose a 1- or 7-day restriction on avatar changes; this does not restrict login, other profile edits or chat. Suspected child sexual abuse or credible threats are urgent safety escalations, not routine warning actions.
- The default avatar remains public while the replacement is pending. In **头像审核**, open the authenticated preview, then approve or reject. Approval publishes a separate re-encoded object which the original presigned upload cannot overwrite. A mutation of the submitted object after submission invalidates the preview/approval; reject it and request a fresh upload. The standard upload endpoint still issues a bearer-like public object URL; pending images are not published to profiles, but this is not a private-upload guarantee.
- For an accepted appeal, **解除复审限制** lets the user upload again. It does not republish a removed or pending photo. Users are directed to ChatStar Support in the system notice. Moderation history keeps the reason, timestamp, operator, and report ID where applicable; it does not keep a displayable copy of the removed photo.

## Verify takedown

1. Confirm the API now returns a default avatar. Already-open clients can still show a previously downloaded image until their profiles refresh.
2. A verified account-owned public R2 avatar is removed at the origin after the DB commit and also queued for retry and cleanup after any original presigned PUT expires. Default/shared assets, unowned legacy objects, and third-party URLs are never automatically deleted. Escalate unowned legacy objects to the storage operator for ownership and reference checks.
3. Check the retired URL and configured delivery aliases without loading the image. If an edge still serves it, purge those exact URLs via the authorized CDN console and verify again. Do not purge the whole zone; don't mark origin/CDN cleanup complete until verified.
