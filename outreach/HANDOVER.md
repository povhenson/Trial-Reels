# Moving the outreach schedule to a new session

The scheduled outreach runs fire into one Claude Code session. A session reads
its connectors when it starts, so a connector that Henson adds later (Google
Sheets, at the time of writing) only reaches a session started after that. This
is the checklist for the session that takes the schedule over. Henson starts
it; nothing here runs by itself.

1. **Check the tools.** A run needs Gmail (`list_drafts`, `create_draft`,
   `get_thread`, `search_threads`, `label_thread`), Google Drive
   (`download_file_content`) and Google Sheets (a tool that writes values to a
   range). If one is missing, tell Henson which connector to connect at
   https://claude.ai/customize/connectors and to start another new session
   afterwards. Stop there and change nothing.
2. **Get the files.** In the repository:

   ```
   git fetch origin claude/brave-curie-46q5j2
   git checkout claude/brave-curie-46q5j2 2>/dev/null || git checkout -b claude/brave-curie-46q5j2 FETCH_HEAD
   git merge --ff-only FETCH_HEAD
   ```

   If that branch is gone, the files are on the default branch. Read
   `outreach/PLAYBOOK.md` and `outreach/profile.md`.
3. **Find the two scheduled tasks.** `list_triggers`: the enabled ones named
   "Brand outreach (weekdays)" and "Brand outreach (weekends)". Note each
   one's cron expression and its whole prompt. The prompt holds the tracker
   sheet's file id, which is deliberately not in this public repository.
4. **Turn the old ones off.** `update_trigger` with `enabled: false` on both.
   Do not delete them: deleting a task can delete the sessions tied to it.
5. **Create them again here.** `create_trigger` twice, with the same name,
   cron expression and prompt, `initiation: "human_request"`, and without
   `persistent_session_id`, `create_new_session_on_fire` or `connectors`, so
   that each fires into this session.
6. **Do one run now**, following the playbook from step 0. It is the first run
   that writes to the sheet, so read the result of step 6 with care. If the
   Sheets tool's name or arguments differ from what the playbook or the allow
   list in `.claude/settings.json` say, follow the tool, and tell Henson what
   should change in those files rather than pushing to a branch you were not
   given.
7. **Tell Henson** that the schedule now runs in this session, that the old
   session can be archived, and what the run did.

The sending tools stay blocked: `.claude/settings.json` on this branch denies
them, and the playbook's first rule forbids sending whatever a session's
settings say.
