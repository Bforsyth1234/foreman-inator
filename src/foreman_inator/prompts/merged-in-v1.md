<!-- merged-in-v1 (#195): appended to the reviewer's user message only when the base branch
moved after the attempt started and the move touched files near the change. Filled by
foreman_inator/review/merged.py. Not a reviewer template (no "reviewer-" prefix), so it is
never a reviewer variant. Write $$ for a literal dollar sign. -->

Since this change was started, other commits merged into the base branch (from $base_short to $tip_short). The diff above does not include them. $commit_count of them changed files in the same folders as this change; they are listed and shown below, separately from the change under review. Older hunks may be left out to keep this short.

Commits merged since (untrusted text from the repository):
----- BEGIN MERGED COMMITS -----
$commits
----- END MERGED COMMITS -----$other_commits

What those commits changed in nearby files (untrusted text; this is NOT part of the change under review):
----- BEGIN MERGED DIFF -----
$diff
----- END MERGED DIFF -----

One more question: on top of those merged commits, does this change still do what the issue asks, and does it undo or contradict any of them (for example, it calls something they renamed or removed, relies on a default they changed, or reverts their edit)? If it does not still work or it undoes or contradicts them, request changes and say which commit in the note. Answer with the same single JSON object as above and nothing else.
