-- What a database of version 10 holds after some use: a row or more in every table.
INSERT INTO conversations (messenger, external_id, screen_name, kind, watch, report, approver) VALUES
    ('work', 'C0000000001', NULL, 'channel', true, true, NULL),
    ('chat', NULL, '승인방', 'one_to_one', true, false, 'approver-1');
INSERT INTO incidents (watch_name, opened_at, thread_ref, status, fix_attempts, resolved_at) VALUES
    ('shop-health', '2026-12-30 01:02:03+00', '171.1', 'resolved', 1, '2026-12-30 02:00:00+00'),
    ('shop-health', '2026-12-31 01:02:03+00', '171.2', 'open', 0, NULL);
INSERT INTO proposals (target, kind, evidence_fingerprint, status) VALUES ('shop', 'speed', 'f1', 'proposed');
INSERT INTO messages (conversation_id, direction, external_id, ident_key, read_via, sender_key, sender_name, sent_at, body, thread_ref, triage) VALUES
    (1, 'in', '171.0001', 'k1', 'api', 'requester-1', '요청자', '2026-12-31 14:59:59.123456+00', '주문 현황을 "표"로 정리해 줘\n— 오늘까지 😀', NULL, 'request'),
    (1, 'in', '171.0002', 'k2', 'api', 'requester-1', '요청자', '2026-12-31 15:00:00+00', NULL, NULL, 'not_request'),
    (1, 'out', '171.0003', 'k3', NULL, NULL, 'mindo', '2026-12-31 15:00:01+00', '알겠습니다', '171.0001', 'n/a');
INSERT INTO tasks (kind, request_message_id, requester_key, conversation_id, thread_ref, status, plan, done_criteria, steps_used, active_seconds, tokens_used, created_at) VALUES
    ('request', 1, 'requester-1', 1, '171.0001', 'done', '["읽기", "표 만들기"]', '["표가 열린다"]', 7, 12.5, 12345, '2026-12-31 15:00:02+00');
INSERT INTO tasks (kind, incident_id, requester_key, conversation_id, status) VALUES ('fix', 2, 'mindo', 1, 'running');
UPDATE messages SET task_id = 1 WHERE id IN (1, 3);
INSERT INTO jobs (kind, payload, status, result) VALUES ('check_command', '{"run": "make test"}', 'done', '{"exit": 0}');
INSERT INTO sandboxes (task_id, container_id, proxy_user, proxy_secret_hash) VALUES (1, 'c1', 'task-1', 'h');
INSERT INTO seen_keys (conversation_id, ident_key, ident_ordinal, via, external_id) VALUES (1, 'k1', 0, 'api', '171.0001'), (1, 'k1', 1, 'api', '171.0009');
INSERT INTO cursors (conversation_id, thread_ref, last_external_id, last_seen_at, last_good_at) VALUES
    (1, '', '171.0003', '2026-12-31 15:00:01+00', '2026-12-31 15:00:01+00'), (1, '171.0001', '171.0003', NULL, NULL);
INSERT INTO task_events (task_id, kind, actor, payload, at) VALUES
    (1, 'request', 'requester-1', '{"text": "주문 현황을 정리해 줘"}', '2026-12-31 15:00:02+00'),
    (1, 'tool_call', 'mindo', '{"tool": "api.orders.GET /orders", "arguments": {"query": {"page": 1}}}', '2026-12-31 15:00:03+00'),
    (1, 'report', 'mindo', '["끝났습니다", null, 1.5, true]', '2026-12-31 15:00:09+00');
INSERT INTO actions (task_id, kind, target, args_fingerprint, result_at, result) VALUES (1, 'api', 'orders', 'f2', now(), '{"status": 200}');
INSERT INTO outbox (task_id, conversation_id, thread_ref, body, client_tag, status, attempts, sent_at, external_id) VALUES
    (1, 1, '171.0001', '끝났습니다', 'tag-1', 'sent', 1, now(), '171.0003'), (NULL, 1, NULL, '아직 못 보냄', 'tag-2', 'pending', 0, NULL, NULL);
INSERT INTO approvals (kind, task_id, action_id, what, why, reversible, args_fingerprint, status, decided_at, decided_by) VALUES
    ('action', 1, 1, 'DELETE /orders/1', '중복 주문', 'no', 'f2', 'approved', now(), 'approver-1');
INSERT INTO approvals (kind, proposal_id, what, reversible, args_fingerprint) VALUES ('proposal', 1, '색인 추가', 'yes', 'f3');
UPDATE proposals SET approval_id = 2;
INSERT INTO egress_grants (task_id, host, command_fingerprint, approval_id) VALUES (1, 'pypi.org', 'f4', 1);
INSERT INTO artifacts (task_id, doc_key, kind, name, version, spec, path, sha256) VALUES (1, 'd1', 'xlsx', '주문.xlsx', 1, '{"sheets": []}', '/a/1', 'h1');
INSERT INTO attachments (message_id, name, size, path, status) VALUES (1, '원본.csv', 10, '/b/1', 'stored');
INSERT INTO watch_state VALUES ('shop-health', 'bad', 2, now());
INSERT INTO check_results (watch_name, result, detail) VALUES ('shop-health', 'bad', 'HTTP 503');
INSERT INTO llm_usage VALUES ('2026-12-31', 'main', 100, 20);
INSERT INTO connections VALUES ('work', 'api', 'connected', 0, NULL, NULL);
INSERT INTO executors VALUES ('office-pc', 'windows', now(), now());
INSERT INTO heartbeats VALUES ('worker', 'w1', now());
INSERT INTO registry_status VALUES ('llm', 'main', 'ok', NULL, now());
INSERT INTO audit_log (kind, actor, subject, detail) VALUES ('no_right', '모르는 사람', 'C9', NULL), ('switched', 'mindo', 'work', '{"to": "web"}');
INSERT INTO egress_log (task_id, host, allowed) VALUES (1, 'example.com', false);
INSERT INTO outbox (conversation_id, body, client_tag, progress) VALUES (1, '긴 글', 'tag-3', '{"sent": 2, "first": "171.0004"}');
INSERT INTO messages (conversation_id, direction, external_id, ident_key, sent_at, body, quoted, mentions_mindo, triage) VALUES (1, 'in', '171.0010', 'k9', '2027-01-01 00:00:00+00', '이거 봐 줘', '전달된 글', true, 'pending');
UPDATE messages SET acknowledged_at = sent_at WHERE id = 1;
UPDATE tasks SET counted_at = '2026-12-31 15:10:00+00', told_waiting_at = '2026-12-31 15:00:05+00' WHERE id = 1;
UPDATE egress_grants SET proxy_user = 'grant1-a', proxy_secret_hash = 'h', ends_at = '2026-12-31 15:20:00+00';
UPDATE tasks SET steps_before = 1, seconds_before = 2.5, tokens_before = 3 WHERE id = 1;
INSERT INTO approvals (kind, task_id, what, reversible, args_fingerprint, reply_event, call_id, tool, status, decided_at, decided_by, used_at) VALUES
    ('action', 1, 'pay {}', 'no', 'f5', 2, 'c1', 'pay', 'approved', now(), 'approver-1', now());
INSERT INTO approvals (kind, task_id, what, reversible, args_fingerprint, reply_event, call_id, tool, status, decided_at, decided_by) VALUES
    ('action', 1, 'pay {}', 'no', 'f5', 3, 'c1', 'pay', 'withdrawn', now(), 'requester-1');
INSERT INTO outbox (conversation_id, body, client_tag, status, approval_id) VALUES (1, '승인 요청', 'tag-4', 'dropped', 4);
UPDATE conversations SET person = 'approver-1' WHERE id = 2;
INSERT INTO failed_documents VALUES (1, 'pdf', 2);
