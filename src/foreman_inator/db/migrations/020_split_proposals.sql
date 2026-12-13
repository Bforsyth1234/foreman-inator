-- 020_split_proposals (#176): the split proposed for a large issue (#50), stored with its
-- ticket. The comment on the issue is still what the user reads; this keeps the same
-- proposal where the worker can read it back, so the issues created from it can be
-- recorded against it.
--
--   split_proposals    the tickets that got a proposal comment. A ticket has at most one
--                      (the bot proposes once per issue). A ticket routed before 020 has
--                      no row: the proposal was not stored, so it reads as "none".
--     created_at       when the proposal was stored (just after the comment was posted).
--   split_sub_issues   the proposal's sub-issues, in the posted order.
--     position         1 is the first.
--     title, body      as posted in the comment.
--     files            JSON list of the rough file guesses; '[]' when there are none.
--     issue_number     the issue created for this sub-issue; NULL until one is recorded.
--     issue_created_at set together with issue_number.
--   split_acceptances  the user accepted the ticket's proposed split.
--     accepted_by      who accepted it.
--     label_event_id   the labeled event that accepted it (the same event again is the
--                      same acceptance, re-read).
--     accepted_at      when it was recorded.
--
-- An issue number is unique in its repository only (GitHub numbers issues per repo), so
-- no index here is unique: split_sub_issues_issue_number serves the per-repo check.
CREATE TABLE split_proposals (
    ticket_id  INTEGER PRIMARY KEY REFERENCES tickets (id),
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE split_sub_issues (
    ticket_id        INTEGER NOT NULL REFERENCES split_proposals (ticket_id),
    position         INTEGER NOT NULL CHECK (position >= 1),
    title            TEXT NOT NULL,
    body             TEXT NOT NULL,
    files            TEXT NOT NULL DEFAULT '[]'
                     CHECK (json_valid(files) AND json_type(files) = 'array'),
    issue_number     INTEGER CHECK (issue_number IS NULL OR issue_number > 0),
    issue_created_at TEXT,
    PRIMARY KEY (ticket_id, position),
    CHECK ((issue_number IS NULL) = (issue_created_at IS NULL))
) STRICT;

CREATE INDEX split_sub_issues_issue_number ON split_sub_issues (issue_number);

CREATE TABLE split_acceptances (
    ticket_id      INTEGER PRIMARY KEY REFERENCES split_proposals (ticket_id),
    accepted_by    TEXT NOT NULL,
    label_event_id INTEGER NOT NULL,
    accepted_at    TEXT NOT NULL
) STRICT;
