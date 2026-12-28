# Progress log (append-only)

One line per finished step: `date time | agent | task | DONE/BLOCKED/PARTIAL | what | verified: cmd -> result | next`.
Times are UTC; on 2026-12-26 they are approximate (about 15 minutes) except the merge times, which GitHub gives. Never edit or delete an earlier line.

2026-12-26 04:30 | PM 09 | take-over check | DONE | re-checked PM 08's hand-off state | verified: git ls-remote both remotes -> integration bef950c, register 337aa1c; sealed_scan control -> token_hits=367 | brief SE for slices 7-8
2026-12-26 04:45 | PM 09 | register | DONE | recorded slices 1-6 merges and PM 09 take-over (adf57f6) | verified: hook on both pushes -> 799 passed; ls-remote -> adf57f6 on both | reporter v2 brief
2026-12-26 05:00 | PM 09 | briefs | DONE | SE slices 7-8, reporter v2 rev 2, Codex fix b3/b4 rev 2, clean-up commands | verified: line and hash checks at bef950c -> all match | sessions start
2026-12-26 05:00 | PM 09 | Codex backlog | PARTIAL | found Codex already did all 4 backlog tasks; PM's backlog rev 2 marked superseded | verified: git worktree list, git merge-tree onto bef950c -> 5 branches, no conflict | SE review
2026-12-26 05:20 | SE 10 | slices 7-8 | DONE | a3c27e2 marker, 5f257ff cohort id, 7341501 contract | verified: gates -> 3484 passed, 0 connects; 4 mutations red | PM re-run
2026-12-26 05:35 | PM 09 | re-run slices 7-8 | DONE | own tree, copy mutations, contract word check | verified: pytest under socket guard -> 3484 passed, 0 connects; 4 mutations red, hashes equal; sealed scan -> 0 | SAE read
2026-12-26 05:40 | owner | ruling 267 | DONE | reporter v2 shows the rule B word counts; AIE 07 choices 1-3 accepted | verified: TOOL_ENDINGS and _check_tool_ending read at bef950c | AIE 07 A/B
2026-12-26 05:45 | SE reviewer | Codex backlog review | DONE | 2 APPROVE, 3 CHANGES REQUESTED, 7 findings (1 M, 6 L) | verified: PM reproduced F1.1, F2.1, F4.1, F5.1 | Codex fix brief
2026-12-26 05:55 | SAE 04 | second read slices 7-8 | DONE | APPROVE, 0 findings | verified: PM re-ran byte proof -> old input + 23-byte marker; M4 mutation red | push on owner's word
2026-12-26 06:15 | PM 09 | merge slices 7-8 | DONE | pushed, PRs mntoyg #44 and org #55, fast-forward integration to 7341501 | verified: 5/5 checks each PR; hook gates -> 3484 passed; ls-remote -> 7341501 both; ff_guard -> exit 0 | run 3 hash, reporter v2
2026-12-26 06:30 | PM 09 | end of day | DONE | register 76f3394, this log, Codex hand-off | verified: git log -> local commits only | owner answers AIE 07; PM measures run 3 hash
2026-12-27 02:00 | PM 09 | resume | DONE | re-checked state after the break; times today are approximate (about 15 minutes) | verified: ls-remote -> integration 7341501 both; post-merge CI -> success both | re-run Codex fixes
2026-12-27 03:40 | PM 09 | Codex round 2 re-run | DONE | 7 fix commits; found 3 Lows (PM-1..3) | verified: gates on 7 trees -> all green, 0 connects; 11 mutations, 3 survive (PM-1) | round 3 brief
2026-12-27 04:30 | PM 09 | Codex round 3 re-run | DONE | PM-1..3 closed | verified: gates -> 3099 and 3105 passed; unlink mutation red | SE second read
2026-12-27 05:10 | SE reviewer | second read of Codex fixes | DONE | 5 APPROVE, 2 CHANGES REQUESTED (1 M, 2 L) | verified: PM reproduced the Linux NotADirectoryError in WSL | round 4 brief
2026-12-27 06:30 | PM 09 | Codex round 4 re-run | DONE | race, observer docs, lock tests | verified: gates -> 3112, 3103, 3101 passed, 0 connects; L7, L8 and guard mutations red; sealed scan of 10 ranges -> 0 | push on owner's word
2026-12-27 07:45 | PM 09 | push Codex branches | DONE | 10 branches to both remotes; 20 draft PRs | verified: ls-remote -> equal; gh pr checks -> 5/5 SUCCESS on all 20 | merge after run 3
2026-12-27 08:00 | PM 09 | run 3 hash | DONE | measured, not frozen | verified: run_cohort check mode at 7341501 -> 86ddae09...4843, 0 connects; control at bef950c -> 3bbce07b | reporter v2
2026-12-27 08:10 | owner | test 17 scope | DONE | AIE 07 rewrites test 17 for ruling 267 (2) | verified: test 17 read at bef950c | AIE 07 reports
2026-12-27 08:40 | AIE 07 | reporter v2 | DONE | e723ac6, c93ba79 on bef950c | verified: gates -> 3505 passed; 19 mutations red | PM re-run
2026-12-27 09:10 | PM 09 | re-run reporter v2 | DONE | own trees at c93ba79 and a local merge onto 7341501 | verified: pytest under socket guard -> 3505 and 3508 passed, 0 connects; 5 mutations red; sealed scan -> 0 | SAE read
2026-12-27 09:15 | owner | ruling 268 | DONE | no stricter checks in reporter v2 | verified: - | SAE 05
2026-12-27 09:50 | SAE 05 | second read reporter v2 | DONE | APPROVE, 1 Low (M7d test lacks a fault trial) | verified: PM reproduced M10 -> 164 passed (survives) | fix and rebase
2026-12-27 10:00 | AIE 07 | fix and rebase | PARTIAL | rebased tip 7d348b8, gates running | verified: pending | PM re-run, push on owner's word
2026-12-27 10:30 | AIE 07 | SAE fix and rebase | DONE | 7d348b8 on 7341501 | verified: PM gates -> 3508 passed, 0 connects; M10 red | push on owner's word
2026-12-27 10:55 | PM 09 | merge reporter v2 | DONE | PRs mntoyg #55, org #66; integration 7341501..7d348b8 | verified: 5/5 checks each; ls-remote -> 7d348b8 both; ff_guard -> exit 0; check mode -> 86ddae09 | freeze draft
2026-12-27 11:20 | AIE 07 | run 3 freeze draft | DONE | snapshot-3 at 7d348b8; draft record and JSON | verified: PM parsed the JSON with freeze_from_mapping -> accepted | live model read
2026-12-27 11:30 | PM 09 | live model read x2 | DONE | under the eval lock, removed each time | verified: digest_matches=yes; observed runtime 0.40.26 vs frozen 0.40.25 | owner ruling
2026-12-27 11:35 | owner | ruling 269 | DONE | accept Ollama 0.40.26 | verified: - | SE 11
2026-12-27 12:00 | PM 09 | re-run runtime pin | DONE | 62481f2 | verified: gates -> 3508 passed, 0 connects; mutation red; sealed scan -> 0 | push, PR, merge
2026-12-27 11:10 | AIE 08 | run 3 re-freeze at 62481f2 | DONE | snapshot-4; draft record and JSON (local) | verified: PM 10 check mode -> 86ddae09, 0 connects; independent recompute equal | live read
2026-12-27 11:14 | PM 10 | live model read | DONE | under the eval lock, removed | verified: runtime 0.40.26 = RUNTIME_VERSION; digest matches | freeze
2026-12-27 11:25 | PM 10 | run 3 | DONE | ruling 270 freeze; 36 trials, exit 0 | verified: lock removed; snapshot clean | report
2026-12-27 11:35 | PM 10 | reporter v2 on run 3 | DONE | ruling 271 attest; COMPLETE, G1-G7 hold | verified: exit 0 | analysis
2026-12-27 13:05 | SE 12 | Codex landing branch | DONE | 257685b; PRs mntoyg #57, org #68 | verified: PM 10 tree ee58166c, gates 3712 passed, 0 connects; CI 5/5 | fast-forward
2026-12-28 00:48 | PM 10 | fast-forward 62481f2..257685b | DONE | both remotes; 22 PRs merged | verified: ls-remote -> 257685b both | Codex tests
2026-12-28 01:50 | SAE 06 | .scratch clean-up | DONE | 26 worktrees, 17 branches | verified: PM 10 counts 79->53, 98->81; kept items intact | owner list
2026-12-28 02:20 | PM 10 | fast-forward 257685b..3788894 | DONE | Codex path-form tests; PRs mntoyg #58, org #69 merged | verified: hook gates 3720 passed on both pushes; ls-remote -> 3788894 both | register
