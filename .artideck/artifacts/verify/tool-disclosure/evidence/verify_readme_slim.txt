==> [1/5] bits style check
/Users/user/Projects/nika-bot-tool-disclosure/scripts/eval_tool_disclosure.py:1:1: BCS003: file exceeds 300 code lines actual=760 expected=<=300 fixable=no severity=warning confidence=high
/Users/user/Projects/nika-bot-tool-disclosure/scripts/eval_tool_disclosure.py:179:5: BCS004: function forwards most parameters untouched to a single callee (tramp data) actual=6/6 params -> self._inner.execute expected=pass_constructed_object_or_inline fixable=no severity=warning confidence=high
  prescription: pass a pre-built object or construct self._inner.execute at the caller instead of forwarding (arguments, call, cancel, session_id, step, turn)
/Users/user/Projects/nika-bot-tool-disclosure/scripts/eval_tool_disclosure.py:390:1: BCS003: function exceeds 48 code lines actual=68 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/scripts/eval_tool_disclosure.py:460:1: BCS003: function exceeds 48 code lines actual=59 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/scripts/eval_tool_disclosure.py:548:1: BCS003: function exceeds 48 code lines actual=80 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/scripts/eval_tool_disclosure.py:548:1: BCS003: function has more than ten local variables actual=14 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/scripts/eval_tool_disclosure.py:752:1: BCS003: function has more than ten local variables actual=15 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/scripts/eval_tool_disclosure.py:792:9: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m0_foundation_v2.py:111:1: BCS003: function exceeds 48 code lines actual=84 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m0_foundation_v2.py:111:1: BCS003: function has more than ten local variables actual=11 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m0_foundation_v2.py:281:1: BCS003: function exceeds 48 code lines actual=110 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m0_foundation_v2.py:281:1: BCS003: function has more than ten local variables actual=18 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m0_foundation_v2.py:398:1: BCS003: function exceeds 48 code lines actual=148 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m0_foundation_v2.py:398:1: BCS003: function has more than ten local variables actual=25 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m0_foundation_v2.py:586:1: BCS003: function exceeds 48 code lines actual=71 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m0_foundation_v2.py:586:1: BCS003: function has more than ten local variables actual=11 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m0_foundation_v2.py:810:1: BCS003: function exceeds 48 code lines actual=73 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m0_foundation_v2.py:810:1: BCS003: function has more than ten local variables actual=11 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:123:1: BCS003: function exceeds 48 code lines actual=91 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:123:1: BCS003: function has more than ten local variables actual=19 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:221:1: BCS003: function exceeds 48 code lines actual=94 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:221:1: BCS003: function has more than ten local variables actual=11 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:332:1: BCS003: function exceeds 48 code lines actual=159 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:332:1: BCS003: function has more than ten local variables actual=27 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:632:1: BCS003: function exceeds 48 code lines actual=155 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:632:1: BCS003: function has more than ten local variables actual=27 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:920:1: BCS003: function exceeds 48 code lines actual=55 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:1063:1: BCS003: function has more than ten local variables actual=13 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:1099:1: BCS003: function exceeds 48 code lines actual=50 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:1099:1: BCS003: function has more than ten local variables actual=11 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:1238:1: BCS003: function exceeds 48 code lines actual=79 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m1_channels_web_feishu.py:1238:1: BCS003: function has more than ten local variables actual=14 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m2_tools_specialists.py:107:1: BCS003: function exceeds 48 code lines actual=92 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m2_tools_specialists.py:107:1: BCS003: function has more than ten local variables actual=13 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m2_tools_specialists.py:212:1: BCS003: function exceeds 48 code lines actual=119 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m2_tools_specialists.py:212:1: BCS003: function has more than ten local variables actual=18 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m2_tools_specialists.py:341:1: BCS003: function exceeds 48 code lines actual=131 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m2_tools_specialists.py:341:1: BCS003: function has more than ten local variables actual=13 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:112:1: BCS003: function exceeds 48 code lines actual=126 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:112:1: BCS003: function has more than ten local variables actual=15 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:251:1: BCS003: function exceeds 48 code lines actual=127 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:251:1: BCS003: function has more than ten local variables actual=17 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:408:1: BCS003: function exceeds 48 code lines actual=79 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:493:1: BCS003: function exceeds 48 code lines actual=87 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:493:1: BCS003: function has more than ten local variables actual=14 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:587:1: BCS003: function exceeds 48 code lines actual=73 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:587:1: BCS003: function has more than ten local variables actual=18 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:673:1: BCS003: function exceeds 48 code lines actual=141 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:673:1: BCS003: function has more than ten local variables actual=24 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:820:1: BCS003: function exceeds 48 code lines actual=64 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:900:1: BCS003: function exceeds 48 code lines actual=118 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:900:1: BCS003: function has more than ten local variables actual=14 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:1035:1: BCS003: function exceeds 48 code lines actual=51 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:1103:1: BCS003: function exceeds 48 code lines actual=51 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:1103:1: BCS003: function has more than ten local variables actual=11 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:1159:1: BCS003: function exceeds 48 code lines actual=56 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m3_memory_wiki_dreaming.py:1220:1: BCS003: function exceeds 48 code lines actual=59 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:105:1: BCS003: function exceeds 48 code lines actual=106 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:105:1: BCS003: function has more than ten local variables actual=22 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:238:1: BCS003: function exceeds 48 code lines actual=80 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:238:1: BCS003: function has more than ten local variables actual=17 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:340:1: BCS003: function exceeds 48 code lines actual=107 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:340:1: BCS003: function has more than ten local variables actual=19 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:519:1: BCS003: function exceeds 48 code lines actual=54 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:616:1: BCS003: function exceeds 48 code lines actual=139 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:616:1: BCS003: function has more than ten local variables actual=31 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:827:1: BCS003: function exceeds 48 code lines actual=59 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:1418:20: BCS011: environment values should be read at the boundary and passed explicitly actual=workspace_module._run_bash_command( expected=explicit_input fixable=no severity=warning confidence=high
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:1442:12: BCS011: environment values should be read at the boundary and passed explicitly actual=asyncio.create_task( expected=explicit_input fixable=no severity=warning confidence=high
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_m4_sandbox_extensions_ops.py:1443:9: BCS011: environment values should be read at the boundary and passed explicitly actual=workspace_module._run_bash_command( expected=explicit_input fixable=no severity=warning confidence=high
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_stage3_specialists.py:496:1: BCS003: function exceeds 48 code lines actual=75 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_stage3_specialists.py:496:1: BCS003: function has more than ten local variables actual=13 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:540:1: BCS003: function exceeds 48 code lines actual=73 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:540:1: BCS003: function has more than ten local variables actual=14 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:615:1: BCS003: function exceeds 48 code lines actual=51 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:684:1: BCS003: function exceeds 48 code lines actual=81 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:684:1: BCS003: function has more than ten local variables actual=17 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:916:1: BCS003: function exceeds 48 code lines actual=67 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:916:1: BCS003: function has more than ten local variables actual=12 expected=<=10 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:1050:1: BCS003: function exceeds 48 code lines actual=52 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:1204:1: BCS003: function exceeds 48 code lines actual=49 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:1398:1: BCS003: function exceeds 48 code lines actual=73 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:1401:5: BCS003: function exceeds 48 code lines actual=63 expected=<=48 fixable=no severity=warning confidence=low
/Users/user/Projects/nika-bot-tool-disclosure/tests/test_tool_disclosure.py:1778:1: BCS003: function exceeds 48 code lines actual=68 expected=<=48 fixable=no severity=warning confidence=low
nika/attachments.py:185:19: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=session_key: str, filename: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `session_key` and `filename` to enforce keyword-only arguments
nika/cli.py:1:1: BCS003: file exceeds 300 code lines actual=964 expected=<=300 fixable=no severity=warning confidence=high
nika/cli.py:261:28: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=doc_token: str, comment_id: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `doc_token` and `comment_id` to enforce keyword-only arguments
nika/cli.py:587:1: BCS003: function exceeds 48 code lines actual=60 expected=<=48 fixable=no severity=warning confidence=low
nika/cli.py:680:1: BCS004: function forwards most parameters untouched to a single callee (tramp data) actual=5/8 params -> HttpDaemonDeps expected=pass_constructed_object_or_inline fixable=no severity=warning confidence=high
  prescription: pass a pre-built object or construct HttpDaemonDeps at the caller instead of forwarding (attachments, auth, bus, ledger, status_provider)
nika/cli.py:680:22: BCS004: function has more than four parameters actual=8 expected=<=6 fixable=no severity=warning confidence=high
nika/cli.py:861:9: BCS013: catch blocks must not return a forged success result actual=return expected=handle_or_rethrow fixable=no severity=warning confidence=low
nika/cli.py:884:1: BCS003: function exceeds 48 code lines actual=207 expected=<=48 fixable=no severity=warning confidence=low
nika/cli.py:884:1: BCS003: function has more than ten local variables actual=40 expected=<=10 fixable=no severity=warning confidence=low
nika/cli.py:1005:21: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/cli.py:1021:13: BCS003: function has more than ten local variables actual=11 expected=<=10 fixable=no severity=warning confidence=low
nika/cli.py:1049:17: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/cli.py:1056:21: BCS013: catch blocks must not return a forged success result actual=return expected=handle_or_rethrow fixable=no severity=warning confidence=low
nika/cli.py:1123:1: BCS003: function has more than ten local variables actual=12 expected=<=10 fixable=no severity=warning confidence=low
nika/config.py:1:1: BCS003: file exceeds 300 code lines actual=339 expected=<=300 fixable=no severity=warning confidence=high
nika/db.py:1:1: BCS003: file exceeds 300 code lines actual=956 expected=<=300 fixable=no severity=warning confidence=high
nika/db.py:559:35: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=thread_key: str, task_id: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `thread_key` and `task_id` to enforce keyword-only arguments
nika/db.py:580:37: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=task_id: str, now: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `task_id` and `now` to enforce keyword-only arguments
nika/db.py:637:9: BCS018: instance method never uses self/this and belongs outside the class (pseudo-OO) actual=NikaLedger._resolve_initial_specialist expected=cohesive_encapsulated_class fixable=no severity=warning confidence=high
  prescription: extract as a module-level function, or move it onto the object it actually manipulates (or mark @staticmethod if intentional)
nika/db.py:697:29: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=active_id: str, now: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `active_id` and `now` to enforce keyword-only arguments
nika/db.py:785:31: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=task_id: str, final_message_id: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `task_id` and `final_message_id` to enforce keyword-only arguments
nika/db.py:841:31: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=task_id: str, final_message_id: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `task_id` and `final_message_id` to enforce keyword-only arguments
nika/dreaming.py:1:1: BCS003: file exceeds 300 code lines actual=383 expected=<=300 fixable=no severity=warning confidence=high
nika/dreaming.py:278:1: BCS003: function has more than ten local variables actual=11 expected=<=10 fixable=no severity=warning confidence=low
nika/eval_runner.py:223:20: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=feature: str, case_id: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `feature` and `case_id` to enforce keyword-only arguments
nika/eval_runner.py:247:30: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=feature: str, case_id: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `feature` and `case_id` to enforce keyword-only arguments
nika/eval_runner.py:277:23: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=feat: str, cid: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `feat` and `cid` to enforce keyword-only arguments
nika/eval_suites_s2.py:216:30: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=did: str, cbk: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `did` and `cbk` to enforce keyword-only arguments
nika/eval_suites_s3.py:1:1: BCS003: file exceeds 300 code lines actual=313 expected=<=300 fixable=no severity=warning confidence=high
nika/events.py:57:5: BCS004: function forwards most parameters untouched to a single callee (tramp data) actual=5/6 params -> self._ledger.append_output_event expected=pass_constructed_object_or_inline fixable=no severity=warning confidence=high
  prescription: pass a pre-built object or construct self._ledger.append_output_event at the caller instead of forwarding (kind, payload, session_id, specialist, task_id)
nika/events.py:118:5: BCS003: function has more than ten local variables actual=13 expected=<=10 fixable=no severity=warning confidence=low
nika/events.py:170:17: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/extensions.py:231:24: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=session_id: str, specialist: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `session_id` and `specialist` to enforce keyword-only arguments
nika/feishu.py:67:28: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=doc_token: str, comment_id: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `doc_token` and `comment_id` to enforce keyword-only arguments
nika/feishu.py:89:28: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=doc_token: str, comment_id: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `doc_token` and `comment_id` to enforce keyword-only arguments
nika/feishu.py:130:17: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/feishu.py:138:17: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/feishu.py:158:21: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/feishu.py:169:13: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/feishu_doc.py:123:1: BCS003: function has more than ten local variables actual=13 expected=<=10 fixable=no severity=warning confidence=low
nika/feishu_doc_lark.py:200:9: BCS018: instance method never uses self/this and belongs outside the class (pseudo-OO) actual=LarkCliDocStore._build_update_cmd expected=cohesive_encapsulated_class fixable=no severity=warning confidence=high
  prescription: extract as a module-level function, or move it onto the object it actually manipulates (or mark @staticmethod if intentional)
nika/feishu_live.py:1:1: BCS003: file exceeds 300 code lines actual=483 expected=<=300 fixable=no severity=warning confidence=high
nika/feishu_live.py:111:25: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=state: str, thread_key: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `state` and `thread_key` to enforce keyword-only arguments
nika/feishu_live.py:230:1: BCS004: parameters repeatedly travel together across functions (data clump) actual=(asr, attachments, fetcher) in 3 functions expected=group_into_value_object fixable=no severity=warning confidence=high
  prescription: group co-occurring parameters (asr, attachments, fetcher) used by parse_feishu_multimodal_message, _extract_media_and_text, _save_standalone_media into a frozen dataclass/struct
nika/feishu_live.py:281:5: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/feishu_live.py:310:1: BCS004: parameters repeatedly travel together across functions (data clump) actual=(attachments, fetcher, mid, parsed) in 3 functions expected=group_into_value_object fixable=no severity=warning confidence=high
  prescription: group co-occurring parameters (attachments, fetcher, mid, parsed) used by _save_post_media, _extract_media_and_text, _save_standalone_media into a frozen dataclass/struct
nika/feishu_live.py:367:1: BCS003: function has more than ten local variables actual=12 expected=<=10 fixable=no severity=warning confidence=low
nika/feishu_live.py:460:17: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/feishu_live.py:522:5: BCS003: function exceeds 48 code lines actual=52 expected=<=48 fixable=no severity=warning confidence=low
nika/feishu_live.py:531:13: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/feishu_live.py:533:17: BCS013: catch blocks must not return a forged success result actual=return expected=handle_or_rethrow fixable=no severity=warning confidence=low
nika/http_app.py:1:1: BCS003: file exceeds 300 code lines actual=771 expected=<=300 fixable=no severity=warning confidence=high
nika/http_app.py:349:33: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=last_seq: int, max_events: int expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `last_seq` and `max_events` to enforce keyword-only arguments
nika/http_app.py:374:28: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=after_seq: int, max_events: int expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `after_seq` and `max_events` to enforce keyword-only arguments
nika/http_app.py:374:28: BCS004: function has more than four parameters actual=5 expected=<=4 fixable=no severity=warning confidence=high
nika/http_app.py:593:1: BCS003: function exceeds 48 code lines actual=118 expected=<=48 fixable=no severity=warning confidence=low
nika/http_app.py:593:1: BCS003: function has more than ten local variables actual=14 expected=<=10 fixable=no severity=warning confidence=low
nika/http_app.py:755:1: BCS003: function exceeds 48 code lines actual=60 expected=<=48 fixable=no severity=warning confidence=low
nika/http_app.py:919:17: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/lark_tools.py:1:1: BCS003: file exceeds 300 code lines actual=388 expected=<=300 fixable=no severity=warning confidence=high
nika/lark_tools.py:100:11: BCS011: environment values should be read at the boundary and passed explicitly actual=dict(os.environ) expected=explicit_input fixable=no severity=warning confidence=high
nika/lark_tools.py:374:31: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=expected_text: str, identity: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `expected_text` and `identity` to enforce keyword-only arguments
nika/lark_tools.py:409:1: BCS003: function exceeds 48 code lines actual=58 expected=<=48 fixable=no severity=warning confidence=low
nika/models.py:225:5: BCS004: parameters repeatedly travel together across functions (data clump) actual=(attempt, cancel, emit, request) in 4 functions expected=group_into_value_object fixable=no severity=warning confidence=high
  prescription: group co-occurring parameters (attempt, cancel, emit, request) used by _invoke, _run_with_fallback, complete, complete_with_preview into a frozen dataclass/struct
nika/packs.py:52:23: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=full_prompt: str, compaction_prompt: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `full_prompt` and `compaction_prompt` to enforce keyword-only arguments
nika/packs.py:65:23: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=red_lines: str, compaction_prompt: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `red_lines` and `compaction_prompt` to enforce keyword-only arguments
nika/pocket.py:1:1: BCS003: file exceeds 300 code lines actual=347 expected=<=300 fixable=no severity=warning confidence=high
nika/pocket.py:125:17: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=base_url: str, token: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `base_url` and `token` to enforce keyword-only arguments
nika/pocket.py:442:17: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/sandbox.py:1:1: BCS003: file exceeds 300 code lines actual=612 expected=<=300 fixable=no severity=warning confidence=high
nika/sandbox.py:123:1: BCS003: function exceeds 48 code lines actual=53 expected=<=48 fixable=no severity=warning confidence=low
nika/sandbox.py:469:1: BCS003: cognitive complexity exceeds fifteen (cognitive_v1 shadow) actual=21 expected=<=15 fixable=no severity=warning confidence=high
  hotspots: ternary@L485(+4), if@L481(+3), for@L483(+3)
nika/sandbox.py:655:1: BCS003: function exceeds 48 code lines actual=80 expected=<=48 fixable=no severity=warning confidence=low
nika/sandbox.py:655:1: BCS003: function has more than ten local variables actual=15 expected=<=10 fixable=no severity=warning confidence=low
nika/sandbox.py:714:15: BCS011: environment values should be read at the boundary and passed explicitly actual=_sanitize_env(os.environ) expected=explicit_input fixable=no severity=warning confidence=high
nika/scheduler.py:1:1: BCS003: file exceeds 300 code lines actual=863 expected=<=300 fixable=no severity=warning confidence=high
nika/scheduler.py:186:5: BCS003: function exceeds 48 code lines actual=57 expected=<=48 fixable=no severity=warning confidence=low
nika/scheduler.py:246:29: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=text: str, alert_reason: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `text` and `alert_reason` to enforce keyword-only arguments
nika/scheduler.py:524:5: BCS003: function exceeds 48 code lines actual=50 expected=<=48 fixable=no severity=warning confidence=low
nika/scheduler.py:641:5: BCS003: function exceeds 48 code lines actual=49 expected=<=48 fixable=no severity=warning confidence=low
nika/scheduler.py:750:9: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/scheduler.py:922:5: BCS003: function exceeds 48 code lines actual=56 expected=<=48 fixable=no severity=warning confidence=low
nika/schedules.py:35:1: BCS003: cognitive complexity exceeds fifteen (cognitive_v1 shadow) actual=16 expected=<=15 fixable=no severity=warning confidence=high
  hotspots: if@L45(+3), if@L39(+2), if@L42(+2)
nika/schedules.py:159:13: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/testing.py:97:19: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=event_id: str, event_date: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `event_id` and `event_date` to enforce keyword-only arguments
nika/testing.py:126:22: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=delivery_id: str, callback_token: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `delivery_id` and `callback_token` to enforce keyword-only arguments
nika/testing.py:167:23: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=path: str, auth: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `path` and `auth` to enforce keyword-only arguments
nika/testing.py:184:32: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=did: str, auth: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `did` and `auth` to enforce keyword-only arguments
nika/tool_compact.py:233:5: BCS004: function forwards most parameters untouched to a single callee (tramp data) actual=6/6 params -> self._inner.execute expected=pass_constructed_object_or_inline fixable=no severity=warning confidence=high
  prescription: pass a pre-built object or construct self._inner.execute at the caller instead of forwarding (arguments, call, cancel, session_id, step, turn)
nika/tools.py:1:1: BCS003: file exceeds 300 code lines actual=343 expected=<=300 fixable=no severity=warning confidence=high
nika/tools.py:110:5: BCS004: function forwards most parameters untouched to a single callee (tramp data) actual=4/6 params -> self._parent.execute expected=pass_constructed_object_or_inline fixable=no severity=warning confidence=high
  prescription: pass a pre-built object or construct self._parent.execute at the caller instead of forwarding (arguments, cancel, step, turn)
nika/tools.py:144:5: BCS003: function has more than ten local variables actual=14 expected=<=10 fixable=no severity=warning confidence=low
nika/wiki.py:1:1: BCS003: file exceeds 300 code lines actual=414 expected=<=300 fixable=no severity=warning confidence=high
nika/wiki.py:59:14: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=pos: int, total: int expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `pos` and `total` to enforce keyword-only arguments
nika/wiki.py:183:18: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=repo_filter: str, query: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `repo_filter` and `query` to enforce keyword-only arguments
nika/wiki.py:239:5: BCS013: catch-all handlers must rethrow or translate at a system boundary actual=unrestricted_catch_all expected=rethrow_or_translate fixable=no severity=warning confidence=low
nika/wiki.py:255:17: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=repo_name: str, rev: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `repo_name` and `rev` to enforce keyword-only arguments
nika/wiki.py:416:26: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=action: str, repo_name: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `action` and `repo_name` to enforce keyword-only arguments
nika/wiki_registry.py:1:1: BCS003: file exceeds 300 code lines actual=615 expected=<=300 fixable=no severity=warning confidence=high
nika/wiki_registry.py:231:1: BCS003: cognitive complexity exceeds fifteen (cognitive_v1 shadow) actual=16 expected=<=15 fixable=no severity=warning confidence=high
  hotspots: if@L241(+3), if@L245(+3), if@L236(+2)
nika/wiki_registry.py:322:5: BCS003: function has more than ten local variables actual=13 expected=<=10 fixable=no severity=warning confidence=low
nika/wiki_registry.py:322:9: BCS018: instance method never uses self/this and belongs outside the class (pseudo-OO) actual=WikiRegistry._scan_repo expected=cohesive_encapsulated_class fixable=no severity=warning confidence=high
  prescription: extract as a module-level function, or move it onto the object it actually manipulates (or mark @staticmethod if intentional)
nika/wiki_registry.py:384:9: BCS018: instance method never uses self/this and belongs outside the class (pseudo-OO) actual=WikiRegistry._enforce_write_boundary expected=cohesive_encapsulated_class fixable=no severity=warning confidence=high
  prescription: extract as a module-level function, or move it onto the object it actually manipulates (or mark @staticmethod if intentional)
nika/wiki_registry.py:414:9: BCS018: instance method never uses self/this and belongs outside the class (pseudo-OO) actual=WikiRegistry._validate_and_postprocess expected=cohesive_encapsulated_class fixable=no severity=warning confidence=high
  prescription: extract as a module-level function, or move it onto the object it actually manipulates (or mark @staticmethod if intentional)
nika/wiki_registry.py:440:5: BCS003: function exceeds 48 code lines actual=52 expected=<=48 fixable=no severity=warning confidence=low
nika/wiki_registry.py:440:5: BCS003: function has more than ten local variables actual=12 expected=<=10 fixable=no severity=warning confidence=low
nika/wiki_registry.py:440:30: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=repo: str, rel_path: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `repo` and `rel_path` to enforce keyword-only arguments
nika/wiki_registry.py:495:20: BCS004: function has more than four parameters actual=7 expected=<=6 fixable=no severity=warning confidence=high
nika/wiki_registry.py:551:1: BCS004: function mutates multiple output container parameters instead of returning a value actual=backlog, orphans, stale, titles expected=return_structured_result fixable=no severity=warning confidence=high
  prescription: return a frozen dataclass/struct containing (backlog, orphans, stale, titles) instead of mutating caller containers
nika/wiki_registry.py:551:21: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=rel: str, text: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `rel` and `text` to enforce keyword-only arguments
nika/wiki_registry.py:551:21: BCS004: function has more than four parameters actual=9 expected=<=6 fixable=no severity=warning confidence=high
nika/wiki_registry.py:581:1: BCS003: function has more than ten local variables actual=14 expected=<=10 fixable=no severity=warning confidence=low
nika/workspace.py:1:1: BCS003: file exceeds 300 code lines actual=392 expected=<=300 fixable=no severity=warning confidence=high
nika/workspace.py:181:16: BCS004: adjacent positional parameters share the same primitive type (easy to swap at call sites) actual=old_text: str, new_text: str expected=keyword_only_or_named_options fixable=no severity=warning confidence=high
  prescription: insert `*` before `old_text` and `new_text` to enforce keyword-only arguments
hint: prefer refactoring; if unavoidable, register bits:prove(BCS003[, test=name]): <minimal reason>; <concrete risk> (budget: 1 per change)
hint: prefer refactoring; if unavoidable, register bits:prove(BCS004[, test=name]): <minimal reason>; <concrete risk> (budget: 1 per change)
hint: prefer refactoring; if unavoidable, register bits:prove(BCS011[, test=name]): <minimal reason>; <concrete risk> (budget: 1 per change)
hint: prefer refactoring; if unavoidable, register bits:prove(BCS018[, test=name]): <minimal reason>; <concrete risk> (budget: 1 per change)
Scanned: 58 files
Violations: 0
Warnings: 198
Improving: 0
Fixable: 0
Suppressed: 0
Skipped (unsupported): 0
Scan errors: 0
Result: WARNING
==> [2/5] ruff check
All checks passed!
==> [3/5] mypy --strict
Success: no issues found in 62 source files
==> [4/5] pytest
============================= test session starts ==============================
platform darwin -- Python 3.11.18, pytest-9.2.0, pluggy-1.7.0
cachedir: .local/cache/pytest
rootdir: /Users/user/Projects/nika-bot-tool-disclosure
configfile: pyproject.toml
testpaths: tests
plugins: anyio-4.16.0, asyncio-1.5.0
asyncio: mode=Mode.AUTO, debug=False, asyncio_default_fixture_loop_scope=function, asyncio_default_test_loop_scope=function
collected 243 items

tests/test_m0_foundation_v2.py .............                             [  5%]
tests/test_m1_channels_web_feishu.py ....................                [ 13%]
tests/test_m2_tools_specialists.py ..................................... [ 28%]
..                                                                       [ 29%]
tests/test_m3_memory_wiki_dreaming.py .........................          [ 39%]
tests/test_m4_sandbox_extensions_ops.py ................................ [ 53%]
.........                                                                [ 56%]
tests/test_stage0_foundation.py .....                                    [ 58%]
tests/test_stage1_backbone.py .........................                  [ 69%]
tests/test_stage2_tools_pocket.py .................                      [ 76%]
tests/test_stage3_specialists.py ......                                  [ 78%]
tests/test_stage4_recovery_daemon.py ....                                [ 80%]
tests/test_tool_disclosure.py .......................................... [ 97%]
......                                                                   [100%]

============================= 243 passed in 16.50s =============================
==> [5/5] dead-code & hygiene check
HYGIENE_OK: zero dead public symbols, zero secret/endpoint leaks
VERIFY_ALL_GREEN
