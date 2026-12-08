-- 017_depends_on: issue dependencies ("Depends on #N" / "Blocked by #N" in the issue body).
--
--   tickets.depends_on  JSON list of issue numbers in the same repo that must be merged
--                       before the ticket starts (tickets.depends.parse_dependencies).
--                       Set when the ticket is created and again when the issue is
--                       edited. '[]' on every row before 017: no dependencies.
ALTER TABLE tickets ADD COLUMN depends_on TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(depends_on) AND json_type(depends_on) = 'array');
