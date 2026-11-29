"""CC-436: copied-store consumer -> local MCP -> publish/readback, without a model."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Thread

from PIL import Image, ImageDraw
import pytest
import requests

from live_contentops import neo_endpoint_executor_v1 as neo
from live_contentops.durable_operational_store_v1 import ContentOpsDurableStore
from live_contentops.native_neo_executor_v1 import bind_native_neo_coordinator
from live_contentops.publication_coordinator_v1 import DurablePublicationCoordinator as Coordinator


@contextmanager
def endpoint(*, fault=None):
    state = {"calls":[],"posts":{},"composer":{},"fault":fault,"uploads":[]}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            path=state['uploads'][0] if state['uploads'] else None
            if not path: self.send_response(404);self.end_headers();return
            data=Path(path).read_bytes()
            self.send_response(200);self.send_header('Content-Type','image/png');self.send_header('Content-Length',str(len(data)))
            self.end_headers();self.wfile.write(data)
        def do_POST(self):
            request=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            method=request['method']; params=request.get('params',{})
            if method == 'initialize': result={"protocolVersion":"2025-03-26","serverInfo":{"name":"fixture-neo"}}
            elif method == 'notifications/initialized':
                self.send_response(202); self.end_headers(); return
            else:
                name=params['name']; args=params['arguments']; state['calls'].append((name,args))
                value=None
                if name=='tabs': text='opened page '+('1' if 'x.com' in args.get('url','') else '2') if args['action']=='new' else ''
                elif name=='tab_groups': text='[task] "codex/cc436-automatic-posts" (pink) pages: '
                elif name=='act':
                    if args['kind']=='dialog_accept':state['beforeunload_dismissed']=True
                    if args['kind']=='fill': state['composer'].setdefault(args['page'],[]).append(args['value'])
                    text='ok'
                elif name=='navigate' and fault=='beforeunload' and not state.get('beforeunload_dismissed'):
                    text='[page 1 dialog open] beforeunload: "" - use act kind="dialog_accept"'
                elif name=='upload': state['uploads'].extend(args['files']); text='ok'
                elif name=='run':
                    code=args['code']; page=1 if 'browser.page(1)' in code else 2; dest='x' if page==1 else 'substack_notes'
                    if not code.startswith('const input='):
                        value={"refs":[{"role":"button","name":n,"ref":"e"+str(i)} for i,n in enumerate(
                            ['New post','Comment','Post','Add post','Choose Files','CC436 image upload'])]+
                            [{"role":"textbox","name":"Post text" if page==1 else "What's on your mind?","ref":"edit"}],
                            "url":"https://x.com/Capitalnicle" if page==1 else "https://substack.com/@capitalchronicle","text":"fixture"}
                        if dest == "x" and fault == "signed_out":
                            value["url"] = "https://x.com/i/flow/login"
                        if dest == "x" and fault == "challenge":
                            value["url"] = "https://x.com/account/access"
                        if dest == "x" and fault == "rate_limit":
                            value["refs"].append({"role": "alert", "name": "Rate limit exceeded."})
                    else:
                        args_in=json.loads(code.split('const input=',1)[1].split(';\n',1)[0]); phase=args_in['phase']
                        if phase=='identity': value={"authenticated":fault!='account',"observed_identity":args_in['expected_identity'] if fault!='account' else None,
                            "observed_at_utc":datetime.now(timezone.utc).isoformat()}
                        elif phase=='publish':
                            actual=state['composer'].get(page,[])
                            if actual!=args_in['posts'] or fault=='composer':
                                value={"status":"FAILED_BEFORE_WRITE","definite_no_write":True,"stage":"BEFORE_PUBLISH_CLICK",
                                    "reason_code":"NEO_COMPOSER_PAYLOAD_MISMATCH"}
                            else:
                                number='123' if page==1 else 'c-456'
                                url='https://x.com/Capitalnicle/status/123' if page==1 else 'https://substack.com/@capitalchronicle/note/c-456'
                                state['posts'][dest]={"public_object_id":number,"public_object_url":url,
                                    "observed_text":'\n\n'.join(actual),"links":[],"public_image_urls":
                                    (['https://pbs.twimg.com/media/card.png'] if dest=='x' else
                                     ['https://substack-post-media.s3.amazonaws.com/public/images/card.png']) if state['uploads'] else []}
                                if fault=='lost_return':
                                    self.send_response(503);self.end_headers();return
                                value={"status":"CLICKED","pre_click_posts":actual,"stage":"PUBLISH_CLICK_ATTEMPTED",
                                    "dispatched_at_utc":datetime.now(timezone.utc).isoformat()}
                        elif phase=='readback':
                            value={"tweets":[state['posts']['x']] if 'x' in state['posts'] else [],
                                "notes":[state['posts']['substack_notes']] if 'substack_notes' in state['posts'] else []}
                        else: value={"ready":True}
                    result={"content":[{"type":"text","text":"ok\nreturn: "+json.dumps({"ok":True,"logs":[],"value":value})}]}
                else: text='ok'
                if name!='run': result={"content":[{"type":"text","text":text}],
                    **({'isError':True} if 'beforeunload:' in text else {})}
            data=('data: \nid: 0\n\ndata: '+json.dumps({"jsonrpc":"2.0","id":request.get('id'),"result":result})+'\n\n').encode()
            self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    try: yield f'http://127.0.0.1:{server.server_port}/mcp',state
    finally: server.shutdown();server.server_close();thread.join()


def copied_store(tmp_path):
    seed=ContentOpsDurableStore(tmp_path/'seed.sqlite3')
    control=seed.get_operating_control()
    seed.update_operating_control(operating_mode='AUTONOMOUS_DEFAULT',expected_state_version=control['state_version'],control_source='CONTROLLED_TEST')
    path=tmp_path/'copied.sqlite3'
    with sqlite3.connect(seed.db_path) as source,sqlite3.connect(path) as target: source.backup(target)
    return ContentOpsDurableStore(path)


def message(store,destination, *, plan_status=False, work=None):
    work = work or 'card-'+destination
    store.create_work_item(story_id=work,work_item_id=work,title='Bound source copy',target_surface='MULTI_PLATFORM')
    value={"work_item_id":work,"plan_hash":"plan","package_identity":"pkg",
        "canonical_url":"https://capitalchronicle.substack.com/p/original-call",
        "payload":"The original conditional call remains in force.",
        "native_payload":{"text":"The original conditional call remains in force."},
        "destination_plan":{"payload_hash":"hash","surface":"X_POST" if destination=='x' else 'SUBSTACK_NOTE'}}
    if plan_status:
        value["plan_status_post"] = work
        value["post_image_policy"] = "CC459_TRADINGVIEW"
    ids=Coordinator._ids(work,'plan',destination)
    store.register_outbox_message(message_id=ids['message_id'],work_item_id=work,destination=destination,payload=json.dumps(value),status='READY')
    return ids,value


def bound(store,tmp_path,work,url):
    return bind_native_neo_coordinator(store,operation_id=work,output_dir=tmp_path/work,
        native_invocation_id='fixture-parent',allow_publish=True,automatic=True,endpoint_client=neo.NeoMcpClient(url))


@pytest.fixture(autouse=True)
def isolated_control(monkeypatch):
    monkeypatch.setattr('live_contentops.llm_operator_control_v1.assert_llm_operator_execution_enabled',lambda:None)
    # Endpoint fixtures exercise exact transport bytes; they have no article
    # workspace. Real image validation has its own CC-463/465 asset fixtures.
    monkeypatch.setattr('live_contentops.publication_image_contract_v1.validate_write',lambda *a:None)


@pytest.mark.parametrize('destination',['x','substack_notes'])
def test_copied_store_posts_and_reconciles_through_endpoint_once(tmp_path, destination, monkeypatch):
    from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of

    store=copied_store(tmp_path);ids,value=message(store,destination)
    operation = value["work_item_id"]
    identity_work_item = "native-neo-operation-" + sha256_of(operation)
    original_list = store.list_outbox_messages
    identity_reads = []

    def scoped_lookup(*, status=None, destination=None, work_item_id=None):
        if destination == "internal:native-neo-tool":
            assert work_item_id, "The alert must not load unrelated Neo packets"
        if work_item_id == identity_work_item:
            identity_reads.append(work_item_id)
        return original_list(status=status, destination=destination, work_item_id=work_item_id)

    with endpoint() as (url,state):
        coordinator,executor=bound(store,tmp_path,operation,url)
        with monkeypatch.context() as patch:
            patch.setattr(store, "list_outbox_messages", scoped_lookup)
            result=coordinator._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert identity_reads
        assert result['status']=='DISPATCH_CONFIRMED',json.dumps(result,indent=2)
        assert result['reconciliation_status']=='RECONCILED_CONFIRMED',result
        again=coordinator._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert again['publish_called'] is False
        clicks=[args for name,args in state['calls'] if name=='run' and '"phase": "publish"' in args['code']]
        assert len(clicks)==1
        assert destination in state['posts']
        assert executor.pending()==[]
        response=next(json.loads(row['payload']) for row in store.list_outbox_messages(destination='internal:native-neo-tool')
            if 'native_tool_observation' in json.loads(row['payload']).get('result',{}))
        assert response['result']['native_tool_observation']['surface']=='NEO_ENDPOINT_EXECUTOR'


def test_cc672_parallel_x_and_notes_keep_their_own_endpoint_replies(tmp_path):
    from threading import Barrier

    store = copied_store(tmp_path)
    with endpoint() as (url, state):
        client = neo.NeoMcpClient(url)
        start = Barrier(2)

        def send(destination):
            ids, intent = message(store, destination)
            coordinator = bind_native_neo_coordinator(store, operation_id=intent["work_item_id"],
                output_dir=tmp_path / destination, native_invocation_id="fixture-parent",
                allow_publish=True, automatic=True, endpoint_client=client)[0]
            start.wait(timeout=10)
            return coordinator._dispatch_message(store.get_outbox_message(ids["message_id"]),
                                                 canonical_url=intent["canonical_url"])

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(send, ("x", "substack_notes")))

        assert [result["status"] for result in results] == ["DISPATCH_CONFIRMED"] * 2, results
        assert {item["destination"] for item in results} == {"x", "substack_notes"}
        assert set(state["posts"]) == {"x", "substack_notes"}
        assert len([name for name, _ in state["calls"] if name == "name_session"]) == 1
        assert len(set(client.pages.values())) == 2


def test_cc672_uncertain_plan_note_keeps_its_claim_without_holding_the_next_note(tmp_path):
    store = copied_store(tmp_path)
    prior, intent = message(store, "substack_notes", plan_status=True)
    store.register_platform_dispatch(dispatch_id=prior["dispatch_id"], message_id=prior["message_id"],
        platform="substack_notes", status="UNKNOWN_WRITE")
    coordinator = Coordinator(store=store, transport_runtime=None)
    day_incident, _ = coordinator._destination_failure_key("substack_notes")
    detail = {"status": "UNKNOWN_WRITE", "safe_error_classification": "AttributeError",
              "dispatch_id": prior["dispatch_id"]}
    coordinator._record_destination_day_failure(intent, "substack_notes", detail)
    with store.get_read_only_connection() as conn:
        assert conn.execute("SELECT 1 FROM incidents WHERE incident_id=?", (day_incident,)).fetchone() is None
    store.register_incident(incident_id=day_incident, work_item_id=intent["work_item_id"],
                            severity="DISPATCH_FAILURE", description=json.dumps(detail))

    current, next_intent = message(store, "substack_notes", work="next-plan-note")
    with endpoint() as (url, state):
        coordinator, _ = bound(store, tmp_path, next_intent["work_item_id"], url)
        outcome = coordinator._dispatch_message(store.get_outbox_message(current["message_id"]),
                                                canonical_url=next_intent["canonical_url"])
        assert outcome["status"] == "DISPATCH_CONFIRMED", outcome
        clicks = [args for name, args in state["calls"]
                  if name == "run" and '"phase": "publish"' in args.get("code", "")]
        assert len(clicks) == 1
    assert store.get_platform_dispatch(prior["dispatch_id"])["status"] == "UNKNOWN_WRITE"


def test_cc672_claimed_plan_root_gets_only_a_readback_extension(tmp_path):
    from live_contentops.neo_destination_handoff_v1 import NeoDestinationHandoff

    store = copied_store(tmp_path)
    ids, intent = message(store, "x", plan_status=True)
    store.register_platform_dispatch(dispatch_id=ids["dispatch_id"], message_id=ids["message_id"],
                                     platform="x", status="UNKNOWN_WRITE")
    handoff = NeoDestinationHandoff(store=store)
    readback = handoff.request(destination="x", action="READBACK", intent=intent)
    assert readback["plan_status_root_readback"]
    assert readback["latest_dispatch_attempt_at_utc"]
    authorization = {"schema_version": "contentops.canonical_machine_authorization.v1",
                     "operating_mode": "AUTONOMOUS_DEFAULT", "destination": "x",
                     "dispatch_attempt_identity": ids["dispatch_id"], "work_item_id": intent["work_item_id"],
                     "payload_hash": intent["destination_plan"]["payload_hash"]}
    write = handoff.request(destination="x", action="PUBLISH", intent=intent, authorization_context=authorization)
    assert "plan_status_root_readback" not in write


@pytest.mark.parametrize("destination", ["x", "substack_notes"])
@pytest.mark.parametrize("page_state", ["found", "absent", "unreadable", "stale", "partial", "after_retry"])
def test_cc735_exact_plan_copy_public_readback(tmp_path, destination, page_state):
    store = copied_store(tmp_path)
    ids, intent = message(store, destination, plan_status=True)
    attempt = datetime.now(timezone.utc) - timedelta(minutes=20)
    store.register_platform_dispatch(dispatch_id=ids["dispatch_id"], message_id=ids["message_id"],
                                     platform=destination, status="UNKNOWN_WRITE")
    with store.get_connection() as conn:
        conn.execute("UPDATE platform_dispatches SET dispatched_at=? WHERE dispatch_id=?",
                     (attempt.isoformat(), ids["dispatch_id"]))
    if page_state == "after_retry":
        store.register_incident(incident_id=Coordinator._retry_incident_id(ids["dispatch_id"]),
            work_item_id=intent["work_item_id"], severity="RECOVERY_AUDIT", description="Retry already claimed.")

    def public_row(number, text, offset):
        suffix = str(number) if destination == "x" else "c-" + str(number)
        path = "/status/" if destination == "x" else "/note/"
        return {"public_object_id": suffix, "public_object_url": neo.ROOTS[destination] + path + suffix,
                "observed_text": text, "published_at_utc": (attempt + timedelta(minutes=offset)).isoformat()}

    matching = public_row(2, intent["payload"], 1)
    before = public_row(1, "An earlier, unrelated post", -2)
    after = public_row(3, "A newer, unrelated post", 2)
    rows = {"found": [after, matching, before], "absent": [after, before], "stale": [before],
            "after_retry": [after, before],
            "partial": [after, {**before, "published_at_utc": None}]}

    class PublicClient:
        def initialize(self):
            pass

        def open(self, dest, url):
            assert dest == destination
            self.url = url
            assert url.endswith("/Capitalnicle" if destination == "x" else "/notes")
            return 1

        def wait(self, page, selector):
            pass

        def call(self, action, params):
            assert action == "navigate"
            self.url = params["url"]

        def run(self, page, phase, **kwargs):
            if page_state == "unreadable":
                raise neo.NeoEndpointError("FIXTURE_PUBLIC_FEED_UNAVAILABLE")
            assert phase == ("x_public_embed" if destination == "x" and "syndication" in self.url else "readback")
            values = ([matching] if self.url == matching["public_object_url"] else
                      [] if self.url in neo.ROOTS.values() else rows[page_state])
            return {"url": self.url, "tweets" if destination == "x" else "notes": values,
                    "visible_note_count": len(values)}

    coordinator, _ = bind_native_neo_coordinator(store, operation_id=intent["work_item_id"],
        output_dir=tmp_path / "neo", native_invocation_id="fixture", automatic=True, endpoint_client=PublicClient())
    result = coordinator.readback_existing_dispatch(ids["dispatch_id"])
    dispatch = store.get_platform_dispatch(ids["dispatch_id"])
    assert result["publish_called"] is False
    if page_state == "found":
        assert result["reconciliation_status"] == "RECONCILED_CONFIRMED"
        assert dispatch["public_object_url"] == matching["public_object_url"]
    elif page_state == "absent":
        assert result["reconciliation_status"] == "RECONCILED_ABSENT_SAFE_TO_RETRY"
        receipt = json.loads(store.list_readbacks_for_dispatch(ids["dispatch_id"])[0]["readback_data"])["readback"]
        assert receipt["public_feed_absence"]["observed_feed_post_ids"] == [after["public_object_id"], before["public_object_id"]]
    else:
        assert result["reconciliation_status"] == "RECONCILIATION_PENDING"
        assert dispatch["status"] == "UNKNOWN_WRITE"


@pytest.mark.parametrize("destination", ["x", "substack_notes"])
def test_cc735_minute_recovers_without_a_pending_packet_and_retries_once(tmp_path, monkeypatch, destination):
    from live_contentops import native_neo_executor_v1, plan_status_posts_v1

    store = copied_store(tmp_path)
    ids, intent = message(store, destination, plan_status=True)
    work = intent["work_item_id"]
    store.register_platform_dispatch(dispatch_id=ids["dispatch_id"], message_id=ids["message_id"],
                                     platform=destination, status="UNKNOWN_WRITE")
    before = store.get_outbox_message(ids["message_id"])["payload"]
    monkeypatch.setattr(plan_status_posts_v1, "validate_status_post_intent", lambda *args, **kwargs: None)
    events = []

    class Transport:
        def readback(self, **kwargs):
            events.append("public_absence")
            return {"write_absent": True}

        def publish(self, **kwargs):
            events.append("retry")
            assert kwargs["authorization_context"]["dispatch_attempt_identity"] == ids["dispatch_id"]
            assert kwargs["intent"] == intent
            return {"status": "UNKNOWN_WRITE", "reason_code": "NEO_RETURN_BINDING_OR_IDENTITY_MISMATCH"}

    coordinator = Coordinator(store=store, transport_runtime=Transport(),
                              readiness_provider=lambda _: {"readiness_state": "READY_AUTHENTICATED"})
    monkeypatch.setattr(coordinator, "_finalize_derivative_intent", lambda *args, **kwargs: "READY")
    monkeypatch.setattr(native_neo_executor_v1, "bind_native_neo_coordinator", lambda *a, **k: (coordinator, None))
    first = neo.resume_stored_requests(store)["requests"]
    assert first[0]["status"] == "RECONCILED_ABSENT_SAFE_TO_RETRY"
    assert first[0]["cause"] == "NEO_RETURN_BINDING_OR_IDENTITY_MISMATCH"
    assert events == ["public_absence", "retry", "public_absence"]
    final = neo.resume_stored_requests(store)["requests"]
    assert final[0]["status"] == "DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE"
    assert neo.resume_stored_requests(store)["requests"] == []
    assert events.count("retry") == 1
    assert store.get_outbox_message(ids["message_id"])["payload"] == before
    with store.get_read_only_connection() as conn:
        history = conn.execute("SELECT description FROM incidents WHERE work_item_id=? AND severity='DISPATCH_OUTCOME'",
                               (work,)).fetchone()
        assert json.loads(history[0])["safe_error_classification"] == "NEO_RETURN_BINDING_OR_IDENTITY_MISMATCH"


@pytest.mark.parametrize('fault',['account','composer'])
def test_wrong_account_or_changed_composer_makes_no_public_post(tmp_path,fault):
    store=copied_store(tmp_path);ids,value=message(store,'x')
    with endpoint(fault=fault) as (url,state):
        c,_=bound(store,tmp_path,value['work_item_id'],url)
        result=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert result['status']=='DEFINITE_NO_WRITE',result
        assert not state['posts']


@pytest.mark.parametrize("fault,cause", [
    ("signed_out", "X_SIGNED_OUT"),
    ("rate_limit", "X_RATE_LIMITED"),
    ("challenge", "X_PLATFORM_RESTRICTION"),
])
def test_cc672_x_day_hold_requires_observed_platform_response(tmp_path, monkeypatch, fault, cause):
    from live_contentops import neo_destination_handoff_v1 as handoff
    from live_contentops import plan_status_posts_v1 as posts

    suspended = tmp_path / "suspended_routes.json"
    monkeypatch.setattr(handoff, "SUSPENDED_ROUTES_FILE", suspended)
    store = copied_store(tmp_path)
    ids, intent = message(store, "x")
    with endpoint(fault=fault) as (url, state):
        coordinator, _ = bound(store, tmp_path, intent["work_item_id"], url)
        result = coordinator._dispatch_message(store.get_outbox_message(ids["message_id"]),
                                               canonical_url=intent["canonical_url"])
        assert result["status"] == "DEFINITE_NO_WRITE", result
        assert result["safe_error_classification"] == cause
        assert coordinator._destination_day_failure("x")["safe_error_classification"] == cause
        assert not state["posts"]
        assert not any(name == "act" for name, _ in state["calls"])
        if fault == "challenge":
            assert json.loads(suspended.read_text(encoding="utf-8")) == {"x": cause}
        else:
            assert not suspended.exists()
            later, _ = message(store, "x", work="later-article")
            assert coordinator._dispatch_message(store.get_outbox_message(later["message_id"]),
                canonical_url=None)["status"] == "DESTINATION_FAILED_ET_DAY_SKIP"

            monkeypatch.setattr(posts, "validate_status_post_intent", lambda *args, **kwargs: None)
            plan, intent = message(store, "x", work="later-plan", plan_status=True)
            plan_coordinator, _ = bound(store, tmp_path, intent["work_item_id"], url)
            outcome = plan_coordinator._dispatch_message(store.get_outbox_message(plan["message_id"]),
                canonical_url=intent["canonical_url"])
            assert outcome["status"] == "DEFINITE_NO_WRITE", outcome
            assert outcome["safe_error_classification"] == cause
            assert not state["posts"]


@pytest.mark.parametrize("retry_fails", [False, True])
def test_cc672_retries_a_proven_preclick_timeout_only_once(tmp_path, monkeypatch, retry_fails):
    from live_contentops import plan_status_posts_v1 as posts

    store = copied_store(tmp_path)
    ids, intent = message(store, "x", plan_status=True)
    monkeypatch.setattr(posts, "validate_status_post_intent", lambda *args, **kwargs: None)
    attempts = []
    prepare = neo.NeoBrowserDriver.prepare

    def interrupted(driver, request, page):
        attempts.append(request["request_sha256"])
        if len(attempts) == 1 or retry_fails:
            raise neo.NeoEndpointError("NEO_RPC_DEADLINE_EXCEEDED")
        return prepare(driver, request, page)

    monkeypatch.setattr(neo.NeoBrowserDriver, "prepare", interrupted)
    with endpoint() as (url, state):
        coordinator, _ = bound(store, tmp_path, intent["work_item_id"], url)
        posts.scope_to_post(coordinator, intent["work_item_id"], {"plan_status_post": intent["work_item_id"]})
        original = store.get_outbox_message(ids["message_id"])
        first = coordinator._dispatch_message(original, canonical_url=intent["canonical_url"])
        assert first["status"] == "RECONCILED_ABSENT_SAFE_TO_RETRY", first
        assert not state["posts"] and coordinator._destination_day_failure("x") is None
        recovery = coordinator.recover_pending()
        coordinator.recover_pending()
        assert store.get_outbox_message(ids["message_id"])["payload"] == original["payload"]
        assert len(attempts) == len(set(attempts)) == 2, recovery
        assert coordinator._retry_already_attempted(ids["dispatch_id"], strict=True)
        clicks = [args for name, args in state["calls"]
                  if name == "run" and '"phase": "publish"' in args.get("code", "")]
        assert len(clicks) == (0 if retry_fails else 1)
        assert store.get_platform_dispatch(ids["dispatch_id"])["status"] == (
            "DERIVATIVE_RECOVERY_RETRY_EXHAUSTED_NO_WRITE" if retry_fails else "DISPATCH_CONFIRMED")


def test_lost_publish_return_recovers_by_readback_without_reposting(tmp_path):
    store=copied_store(tmp_path);ids,value=message(store,'x')
    with endpoint(fault='lost_return') as (url,state):
        c,e=bound(store,tmp_path,value['work_item_id'],url)
        first=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert state['posts'].keys()=={'x'}
        # The lost click observation is never repeated; the coordinator's first
        # recovery read may already have confirmed it in this same invocation.
        c2,e2=bound(store,tmp_path,value['work_item_id'],url)
        recovered=c2.readback_existing_dispatch(ids['dispatch_id'])
        assert store.get_platform_dispatch(ids['dispatch_id'])['status']=='DISPATCH_CONFIRMED',recovered
        clicks=[a for n,a in state['calls'] if n=='run' and '"phase": "publish"' in a['code']]
        assert len(clicks)==1


def test_copied_store_runs_in_plain_python_child_with_no_codex_dispatch(tmp_path):
    store=copied_store(tmp_path)
    for destination in ('x','substack_notes'):message(store,destination)
    card=tmp_path/'media'/'card.png';card.parent.mkdir()
    Image.new('RGB',(256,256),'navy').save(card)
    for destination in ('x','substack_notes'):
        row=store.list_outbox_messages(destination=destination)[0]
        value=json.loads(row['payload'])
        value['media_assets']=[{'asset_id':'card','path':str(card),'sha256':sha256(card.read_bytes()).hexdigest()}]
        store.finalize_outbox_payload_before_dispatch(message_id=row['message_id'],payload=json.dumps(value),status='READY')
    with endpoint() as (url,state):
        code='''
import json,sys
import requests
from pathlib import Path
from live_contentops.durable_operational_store_v1 import ContentOpsDurableStore
from live_contentops.native_neo_executor_v1 import bind_native_neo_coordinator
from live_contentops.neo_endpoint_executor_v1 import NeoMcpClient
from live_contentops import llm_operator_control_v1
from live_contentops import neo_destination_handoff_v1
from live_contentops import publication_image_contract_v1
llm_operator_control_v1.assert_llm_operator_execution_enabled=lambda:None
publication_image_contract_v1.validate_write=lambda *a:None
neo_destination_handoff_v1.SUSPENDED_ROUTES_FILE=Path(sys.argv[1]).parent/'fixture-suspended-routes-absent.json'
neo_destination_handoff_v1.NEO_WRITE_PROHIBITED={}  # as tests/conftest.py: the X Neo-write bar lifted
s=ContentOpsDurableStore(Path(sys.argv[1]),auto_migrate=False)
class ImageHttp:
 def get(self,url,**kwargs):
  assert url.startswith(('https://pbs.twimg.com/media/','https://substack-post-media.s3.amazonaws.com/'))
  return requests.get(sys.argv[2].replace('/mcp','/card.png'),**kwargs)
for destination in ('x','substack_notes'):
 row=s.list_outbox_messages(destination=destination)[0]
 value=json.loads(row['payload'])
 client=NeoMcpClient(sys.argv[2]);client.image_http=ImageHttp()
 c,e=bind_native_neo_coordinator(s,operation_id=value['work_item_id'],output_dir=Path(sys.argv[1]).parent/destination,
  native_invocation_id='plain-python',allow_publish=True,automatic=True,endpoint_client=client)
 result=c._dispatch_message(row,canonical_url=value['canonical_url'])
 assert result['status']=='DISPATCH_CONFIRMED',result
 assert result['reconciliation_status']=='RECONCILED_CONFIRMED',result
print('X_AND_NOTE_CONFIRMED_WITHOUT_MODEL_OR_CODEX_CHILD')
'''
        result=subprocess.run([sys.executable,'-c',code,str(store.db_path),url],capture_output=True,text=True,timeout=35)
        assert result.returncode==0,result.stderr+result.stdout
        assert 'X_AND_NOTE_CONFIRMED_WITHOUT_MODEL_OR_CODEX_CHILD' in result.stdout
        assert state['posts'].keys()=={'x','substack_notes'}
        assert state['uploads']==[str(card),str(card)]


def test_company_readback_waits_for_the_exact_post_body(monkeypatch):
    url='https://www.linkedin.com/feed/update/urn:li:activity:123/'
    text='Gold trend-long: 76 trades, 0.391R per trade.'
    events=[]
    class Client:
        def call(self,name,args):events.append(name)
        def snapshot(self,page):return {'url':url,'text':'Capital Chronicle'}
        def wait(self,page,selector):events.append('post-selector')
        def wait_text(self,page,value):
            assert value==text
            events.append('target-text')
        def run(self,page,phase,**kwargs):
            assert events[-1]=='target-text'
            return {'posts':[{'public_object_id':'urn:li:activity:123','public_object_url':url,
                'observed_identity':'linkedin:company:143198922','observed_text':text,'links':[],
                'public_image_urls':[]}]}
    monkeypatch.setattr(neo,'compare_public_images',lambda request,observed,**kwargs:observed)
    result=neo.NeoBrowserDriver(Client()).article_readback({'destination':'linkedin_company',
        'public_object_url':url,'expected_identity':'linkedin:company:143198922','request_sha256':'x'},1,posts=[text])
    assert result['status']=='SUCCESS' and result['content_verified']
    assert events==['navigate','post-selector','target-text']


@pytest.mark.parametrize('case', ['loaded_feed', 'empty_feed', 'partial_target', 'wrong_identity'])
def test_company_target_wait_timeout_still_observes_the_feed_before_absence(case):
    url = 'https://www.linkedin.com/company/143198922/admin/page-posts/published/'
    text = 'Bitcoin trend-long: 281 trades, 0.197R per trade; always long: 704 trades, 0.086R.'
    identity = 'linkedin:company:143198922'
    events = []
    class Client:
        def wait(self, page, selector): events.append('loaded-post-selector')
        def wait_text(self, page, value):
            events.append('target-wait-timeout')
            raise neo.NeoEndpointError('NEO_TOOL_ERROR_WAIT')
        def snapshot(self, page): return {'url': url}
        def run(self, page, phase, **kwargs):
            events.append(phase)
            if phase == 'article_identity':
                return {'authenticated': True, 'observed_identity':
                    'linkedin:company:other' if case == 'wrong_identity' else identity}
            assert phase == 'article_readback'
            observed = text[:60] + ' incomplete' if case == 'partial_target' else 'Earlier confirmed research article.'
            return {'posts': [] if case == 'empty_feed' else [{
                'public_object_id': 'urn:li:activity:old', 'public_object_url': 'https://www.linkedin.com/feed/update/urn:li:activity:old/',
                'observed_identity': identity, 'observed_text': observed, 'links': []}]}
    result = neo.NeoBrowserDriver(Client()).article_readback({'destination': 'linkedin_company',
        'entry_url': url, 'expected_identity': identity, 'request_sha256': 'exact-readback'}, 1, posts=[text])
    assert events[:3] == ['loaded-post-selector', 'target-wait-timeout', 'article_readback']
    assert result.get('target_post_absent') is (True if case == 'loaded_feed' else None)
    assert result.get('verified') is False


def test_local_endpoint_only():
    with pytest.raises(ValueError,match='NEO_LOCAL_ENDPOINT_REQUIRED'): neo.NeoMcpClient('https://example.com/mcp')


@pytest.mark.parametrize('font_size',[12,18,34])
def test_public_pixel_comparison_accepts_compression_and_rejects_changed_level(tmp_path,font_size):
    image=Image.new('RGB',(512,320),'white'); draw=ImageDraw.Draw(image)
    draw.rectangle((10,10,490,300),outline='black',width=3)
    draw.text((30,80),'CALL LEVEL 1234',fill='black',font_size=font_size)
    path=tmp_path/'card.png';image.save(path)
    source_hash=sha256(path.read_bytes()).hexdigest()
    request={'destination':'x','content_binding':{'media_manifest':[{'path':str(path),'sha256':source_hash}]}}
    observed={'public_object_url':'https://x.com/Capitalnicle/status/123','public_image_urls':['https://pbs.twimg.com/media/card.jpg']}
    class Http:
        def __init__(self,img): self.img=img
        def get(self,*args,**kwargs):
            buffer=BytesIO();self.img.save(buffer,format='JPEG',quality=95)
            class Response:
                status_code=200
                def raise_for_status(self):pass
                def iter_content(self,size):yield buffer.getvalue()
            return Response()
    good=neo.compare_public_images(request,observed,http=Http(image))
    assert good['media_comparisons'][0]['source_pixels_match'] is True
    altered=image.copy();d=ImageDraw.Draw(altered);d.rectangle((30,80,330,120),fill='white');d.text((30,80),'CALL LEVEL 1284',fill='black',font_size=font_size)
    bad=neo.compare_public_images(request,observed,http=Http(altered))
    assert bad['media_comparisons'][0]['source_pixels_match'] is False


def test_status_minute_consumer_selects_automatic_executor(tmp_path,monkeypatch):
    from live_contentops import plan_status_posts_v1 as posts,plan_call_cards_v1 as cards,plan_analysis_pages_v1 as pages
    # The consumer passes this factory to the actual card owner. Exercise that
    # factory, rather than duplicating the production binding in the assertion.
    store=copied_store(tmp_path);seen=[]
    def publish_cards(store,**kw):
        coordinator=kw['coordinator_for']('fresh-card',tmp_path/'fresh-card')
        executor=coordinator.transport_runtime._neo_transport.native_executor
        seen.append(executor)
        return {'posts':[]}
    monkeypatch.setattr(cards,'publish_ready',publish_cards)
    monkeypatch.setattr(pages,'distribute_links',lambda store,**kw:{'links':[]})
    posts.publish_ready(store,root=tmp_path,now=datetime.now(timezone.utc),automatic_neo=True)
    assert isinstance(seen[0],neo.EndpointNeoExecutor)
    assert seen[0].identity_at_action is True


def test_transient_endpoint_outage_keeps_exact_unclaimed_request_pending(tmp_path,monkeypatch):
    from live_contentops.native_neo_executor_v1 import NativeNeoInputRequired
    store=copied_store(tmp_path);ids,value=message(store,'x')
    with endpoint() as (url,state):
        c,e=bound(store,tmp_path,value['work_item_id'],url)
        original=e.client.initialize
        monkeypatch.setattr(e.client,'initialize',lambda: (_ for _ in ()).throw(neo.NeoEndpointError('OFFLINE')))
        first=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert first['status']=='NATIVE_NEO_TOOL_PENDING',first
        request=first['native_tool_request']['request']
        assert e._get(request['request_sha256'],'started') is None
        monkeypatch.setattr(e.client,'initialize',original)
        second=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert second['status']=='DISPATCH_CONFIRMED',second
        assert e._get(request['request_sha256'],'response') is not None


def test_default_manual_binding_never_calls_browser_endpoint(tmp_path,monkeypatch):
    from live_contentops.native_neo_executor_v1 import NativeNeoExecutor
    store=copied_store(tmp_path);ids,value=message(store,'x')
    monkeypatch.setattr(neo.NeoMcpClient,'initialize',lambda: pytest.fail('manual binding touched real browser'))
    c,e=bind_native_neo_coordinator(store,operation_id=value['work_item_id'],output_dir=tmp_path/'manual',
        native_invocation_id='manual',allow_publish=True)
    assert type(e) is NativeNeoExecutor
    result=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
    assert result['status']=='NATIVE_NEO_TOOL_PENDING'


def test_shortened_link_readback_requires_its_exact_bound_destination():
    request={'destination':'x','canonical_url':'https://capitalchronicle.substack.com/p/right-plan'}
    text='Read https://capitalchronicle.substack.com/p/right-plan'
    observed={'observed_text':'Read capitalchronicle.substack.com/p/right-plan',
        'public_object_url':'https://x.com/Capitalnicle/status/123','links':[{
            'text':'capitalchronicle.substack.com/p/right-plan','url':'https://t.co/a',
            'expanded_url':'https://capitalchronicle.substack.com/p/right-plan'}]}
    assert neo.NeoBrowserDriver._matches(request,text,observed)
    observed['links'][0]['expanded_url']='https://capitalchronicle.substack.com/p/wrong-plan'
    assert not neo.NeoBrowserDriver._matches(request,text,observed)


@pytest.mark.parametrize("export_status", ["OK", "EXPORT_STALE"])
def test_cli_publish_passes_automatic_transport_to_the_real_consumer(tmp_path,monkeypatch,capsys,export_status):
    from scripts import plan_status_posts as cli
    from live_contentops import plan_status_posts_v1 as posts,plan_analysis_pages_v1 as pages
    from live_contentops import pinned_result_scorecard_v1,event_timestamp_v1,event_pack_v1
    from live_contentops import plan_reader_editorial_v1, x_reply_bot_v1, x_reply_tabs_v1
    from live_contentops import audience_collection_v1, model_invocation_usage_v1, call_followups_v1
    from live_contentops import daily_trend_board_v1, heavy_news_quotes_v1, substack_daily_note_v1
    store=copied_store(tmp_path);seen=[]
    # New minute consumers are outside this transport test. In particular, no
    # real Main export or editorial CLI may be used by a controlled fixture.
    monkeypatch.setattr(posts,'read_export',lambda *a,**kw:{'status':{'plans':[]}})
    monkeypatch.setattr(plan_reader_editorial_v1,'run_due',lambda *a,**kw:{'status':'OK','pages':[]})
    monkeypatch.setattr(call_followups_v1,'minute_due',lambda *a,**kw:{'status':'NO_DUE_WORK'})
    monkeypatch.setattr(daily_trend_board_v1, 'run_due', lambda *a, **kw: {})
    monkeypatch.setattr(heavy_news_quotes_v1, 'refresh_due', lambda *a, **kw: {})
    monkeypatch.setattr(substack_daily_note_v1, 'run_due', lambda *a, **kw: {})
    monkeypatch.setattr(x_reply_bot_v1,'refresh_due',lambda *a,**kw:{'status':'NO_DUE_WORK'})
    monkeypatch.setattr(x_reply_bot_v1,'observe_due',lambda *a,**kw:{'status':'NO_DUE_WORK'})
    monkeypatch.setattr(x_reply_tabs_v1,'refresh_due',lambda *a,**kw:{'status':'NO_DUE_WORK'})
    monkeypatch.setattr(audience_collection_v1,'run_collection',lambda *a,**kw:{'collected':0})
    monkeypatch.setattr(model_invocation_usage_v1,'import_native_invocations',lambda *a,**kw:{'imported':0})
    recovery = []
    monkeypatch.setattr(neo, 'resume_stored_requests', lambda s: recovery.append(s.db_path) or {'requests': []})
    monkeypatch.setattr(cli,'queue_posts',lambda *a,**kw:{'status':export_status,'latest_states':{},'active_recoveries':{}})
    monkeypatch.setattr(pinned_result_scorecard_v1,'refresh_scorecard',lambda *a,**kw:{'status':'CONFIRMED'})
    monkeypatch.setattr(pages,'resume_discord_links',lambda *a,**kw:[])
    monkeypatch.setattr(event_timestamp_v1,'maintain_timestamps',lambda:{'status':'OK'})
    monkeypatch.setattr(event_pack_v1,'run_due_packs',lambda *a,**kw:{'status':'OK'})
    monkeypatch.setattr(posts,'publish_ready',lambda s,**kw:seen.append((s.db_path,kw)) or {'posts':[]})
    assert cli.main(['--store',str(store.db_path),'--publish']) == (0 if export_status == 'OK' else 1)
    assert recovery == [store.db_path]
    if export_status == 'EXPORT_STALE':
        assert seen == []
        return
    assert len(seen)==3
    assert all(path==store.db_path for path,_ in seen)
    # CC-543's API alerts precede editorial work; the later browser phase
    # still selects CC-436's endpoint executor without a Codex tool step.
    assert seen[0][1]['immediate_only'] is True
    assert seen[1][1]['automatic_neo'] is True and seen[1][1]['alert_filter'] is True
    assert seen[2][1]['automatic_neo'] is True and seen[2][1]['alert_filter'] is False
    assert json.loads(capsys.readouterr().out)['neo_stored_requests'] == {'requests': []}


def test_larger_neo_dom_result_reads_only_documented_local_output(tmp_path,monkeypatch):
    folder=tmp_path/'.browseros'/'tool-output';folder.mkdir(parents=True)
    path=folder/'evaluate_in_page-test.txt'
    data={'tweets':[{'observed_text':'Bound public copy'}],'notes':[]}
    path.write_text('[UNTRUSTED_PAGE_CONTENT nonce=test]\n'+json.dumps(data)+'\n[END_UNTRUSTED_PAGE_CONTENT nonce=test]',encoding='utf-8')
    c=neo.NeoMcpClient()
    monkeypatch.setattr(c,'call',lambda *a,**kw:{'structuredContent':{'ok':True,'value':{'neo_output_file':str(path)}}})
    assert c.run(1,'readback')==data
    monkeypatch.setattr(c,'call',lambda *a,**kw:{'structuredContent':{'ok':True,'value':{'neo_output_file':str(tmp_path/'outside.txt')}}})
    with pytest.raises(neo.NeoEndpointError,match='NEO_DOM_OUTPUT_PATH_INVALID'):c.run(1,'readback')


def test_large_preclick_posts_load_the_actual_bounded_observation(tmp_path,monkeypatch):
    folder=tmp_path/'.browseros'/'tool-output';folder.mkdir(parents=True)
    path=folder/'preclick.txt';actual=['Bound public copy. '*500]
    path.write_text(json.dumps(actual),encoding='utf-8')
    c=neo.NeoMcpClient()
    monkeypatch.setattr(c,'call',lambda *a,**kw:{'structuredContent':{'ok':True,'value':
        {'status':'CLICKED','pre_click_posts':{'neo_output_file':str(path)}}}})
    assert c.run(1,'publish')['pre_click_posts']==actual
    path=tmp_path/'outside.txt'
    with pytest.raises(neo.NeoEndpointError,match='NEO_DOM_OUTPUT_PATH_INVALID'):c.run(1,'publish')


def test_repaired_transport_supersedes_only_a_proven_preclick_refusal(tmp_path,monkeypatch):
    store=copied_store(tmp_path);ids,value=message(store,'substack_notes')
    with endpoint(fault='composer') as (url,state):
        c,e=bound(store,tmp_path,value['work_item_id'],url)
        e.executor_revision='old-source'
        failed=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert failed['status']=='DEFINITE_NO_WRITE',failed
        packets=[json.loads(r['payload']) for r in store.list_outbox_messages(destination='internal:native-neo-tool')]
        request=next(p['request'] for p in packets if p.get('request',{}).get('action')=='PUBLISH')
        original=e._get(request['request_sha256'],'response')
        base={k:v for k,v in request.items() if k!='request_sha256'}
        assert e.fresh_publish_request(base) is None  # unchanged code never repeats its failed attempt
        e.executor_revision='repaired-source'
        refreshed=e.fresh_publish_request(base)
        assert refreshed['supersedes_prewrite_no_write_sha256']
        assert all(refreshed[k]==v for k,v in base.items())
        assert e._get(request['request_sha256'],'response')==original
        ambiguous={**original['result'],'status':'UNKNOWN_WRITE','definite_no_write':False,
                   'stage':'PUBLISH_CLICK_ATTEMPTED'}
        monkeypatch.setattr(e,'_get',lambda *a:{'result':ambiguous})
        assert e.fresh_publish_request(base) is None


@pytest.mark.parametrize("destination", ["linkedin", "linkedin_company"])
def test_cc536_claimed_linkedin_retry_rechecks_identity_after_proven_no_write(tmp_path, destination):
    from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of

    store = copied_store(tmp_path)
    work = "cc536-measured-odds-5"
    store.create_work_item(work_item_id=work, story_id=work, title="Article", target_surface="MULTI_PLATFORM")
    executor = neo.EndpointNeoExecutor(store, operation_id=work, output_dir=tmp_path / "native",
                                       native_invocation_id="test", allow_publish=True)
    store.register_outbox_message(message_id="bound", work_item_id=work, destination=destination,
        payload=json.dumps({"measured_odds_piece": work}), status="READY")
    dispatch_id = "dispatch_bound"
    assert store.claim_platform_dispatch_attempt(dispatch_id=dispatch_id, message_id="bound", platform=destination)
    request = {"action": "PUBLISH", "destination": destination, "work_item_id": work,
               "dispatch_attempt_identity": dispatch_id, "payload_hash": "same-copy"}
    request_hash = sha256_of(request)
    original = {"result": {"status": "FAILED_BEFORE_WRITE", "stage": "BEFORE_PUBLISH_CLICK",
        "reason_code": "NEO_SIGNED_IN_ACCOUNT_MISMATCH", "definite_no_write": True, "public_write_performed": False,
        "neo_executor_revision": executor.executor_revision, "native_tool_return_sha256": "retained-return"}}
    executor._put(request_hash, "response", original, work)
    assert executor.fresh_publish_request(request) is None
    store.register_reconciliation(reconciliation_id="reconciliation_bound", work_item_id=work,
                                  status="RECONCILED_ABSENT_SAFE_TO_RETRY")
    renewed = executor.fresh_publish_request(request)
    assert renewed == {**request, "supersedes_prewrite_no_write_sha256": sha256_of(original)}
    renewed_hash = sha256_of(renewed)
    executor._put(renewed_hash, "response", original, work)
    assert executor.fresh_publish_request(request) == renewed
    assert executor._get(request_hash, "response") == original
    store.set_dispatch_status(dispatch_id, "UNKNOWN_WRITE")
    assert executor.fresh_publish_request(request) is None


@pytest.mark.parametrize("target_matches",[False,True])
def test_cc536_linkedin_exit_page_follows_only_the_exact_visible_canonical(monkeypatch,target_matches):
    c=neo.NeoMcpClient();short='https://lnkd.in/exact';canonical='https://capitalchronicle.substack.com/p/method'
    target=canonical if target_matches else 'https://example.test/other'
    first={'url':short,'text':f'This link will take you to a page\n- link "{target}" [ref=e1] [url="{target}"]',
        'refs':[{'role':'link','name':target,'ref':'e1'}]}
    clicks=[]
    monkeypatch.setattr(c,'open',lambda *args:1)
    monkeypatch.setattr(c,'snapshot',lambda page:{'url':canonical} if clicks else first)
    monkeypatch.setattr(c,'act',lambda *args,**kwargs:clicks.append(kwargs))
    assert c.verify_link(short,canonical) is target_matches
    assert len(clicks)==int(target_matches)


@pytest.mark.parametrize("case,allowed", [("exact_absence",True),("wrong_intent",False),("before_claim",False),("empty_feed",False)])
def test_cc536_lost_article_claim_needs_exact_later_absence_before_new_native_identity(tmp_path,case,allowed):
    from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
    store=copied_store(tmp_path)
    store.create_work_item(story_id="article",work_item_id="article",title="Article",target_surface="MULTI_PLATFORM")
    exe=neo.EndpointNeoExecutor(store,operation_id="article",output_dir=tmp_path/'native',native_invocation_id="test",allow_publish=True)
    base={"action":"PUBLISH","destination":"linkedin_company","work_item_id":"article","intent_sha256":"exact-intent",
        "package_identity":"exact-package","payload_hash":"exact-text","expected_identity":"linkedin:company:143198922","canonical_url":"https://capitalchronicle.substack.com/p/article"}
    claim={"native_invocation_id":"lost-run","begun_at_utc":"2026-11-14T08:18:00+00:00"}
    exe._put(sha256_of(base),'started',claim,'article')
    read={**base,"action":"READBACK","entry_url":"https://www.linkedin.com/company/143198922/admin/page-posts/published/",
        "latest_dispatch_attempt_at_utc":"2026-11-14T08:00:00+00:00"}
    if case=='wrong_intent': read['intent_sha256']='other-intent'
    read['request_sha256']=sha256_of(read)
    result={"target_post_absent":True,"authenticated":True,"activity_feed_loaded":case!='empty_feed',
        "observed_profile_url":read['entry_url'],"native_tool_return_sha256":"actual-observation",
        "native_tool_observation":{"observed_at_utc":"2026-11-14T08:12:00+00:00" if case=='before_claim' else "2026-11-14T08:58:00+00:00"}}
    exe._put(read['request_sha256'],'request',{'request':read},'article')
    exe._put(read['request_sha256'],'response',{'result':result},'article')
    refreshed=exe.fresh_publish_request(base)
    assert bool(refreshed) is allowed
    assert exe._get(sha256_of(base),'started')==claim
    if allowed:
        assert refreshed['supersedes_reconciled_absent_claim_sha256']
        exe._put(sha256_of(refreshed),'started',{'native_invocation_id':'next-run','begun_at_utc':'2026-11-14T09:00:00+00:00'},'article')
        assert exe.fresh_publish_request(base)==refreshed


@pytest.mark.parametrize('destination', ['substack_notes', 'x'])
@pytest.mark.parametrize('case', ['exact_absence', 'missing_read', 'wrong_intent', 'before_claim', 'empty_feed', 'known_object'])
def test_cc603_uncertain_post_renews_only_after_exact_later_absence(tmp_path, destination, case):
    from live_contentops.capital_chronicle_latest_report_consumer_v1 import sha256_of
    store = copied_store(tmp_path)
    store.create_work_item(story_id='followup', work_item_id='followup', title='Follow-up', target_surface='MULTI_PLATFORM')
    exe = neo.EndpointNeoExecutor(store, operation_id='followup', output_dir=tmp_path/'native',
                                 native_invocation_id='test', allow_publish=True)
    profile = 'https://substack.com/@capitalchronicle' if destination == 'substack_notes' else 'https://x.com/Capitalnicle'
    base = {'action':'PUBLISH', 'destination':destination, 'work_item_id':'followup', 'intent_sha256':'bound-intent',
            'package_identity':'bound-package', 'payload_hash':'bound-copy', 'expected_identity':profile.rsplit('/', 1)[-1],
            'canonical_url':None}
    key = sha256_of(base)
    claim = {'native_invocation_id':'original-run', 'begun_at_utc':'2026-11-15T21:51:00+00:00'}
    original = {'status':'UNKNOWN_WRITE', **({'public_object_id':'known-object'} if case == 'known_object' else {})}
    exe._put(key, 'started', claim, 'followup')
    exe._put(key, 'response', {'result':original}, 'followup')
    read = {**base, 'action':'READBACK', 'entry_url':profile, 'latest_dispatch_attempt_at_utc':claim['begun_at_utc']}
    if case == 'wrong_intent':
        read['intent_sha256'] = 'another-intent'
    read['request_sha256'] = sha256_of(read)
    if case != 'missing_read':
        exe._put(read['request_sha256'], 'request', {'request':read}, 'followup')
        exe._put(read['request_sha256'], 'response', {'result':{
            'target_post_absent':True, 'authenticated':True, 'activity_feed_loaded':case != 'empty_feed',
            'observed_profile_url':profile, 'native_tool_return_sha256':'retained-browser-return',
            'native_tool_observation':{'observed_at_utc':
                '2026-11-15T21:40:00+00:00' if case == 'before_claim' else '2026-11-15T23:12:00+00:00'}}}, 'followup')
    renewed = exe.fresh_publish_request(base)
    assert bool(renewed) is (case == 'exact_absence')
    assert exe._get(key, 'started') == claim
    assert exe._get(key, 'response')['result'] == original
    if renewed:
        exe._put(sha256_of(renewed), 'started', {'native_invocation_id':'resumed-run',
                     'begun_at_utc':'2026-11-15T23:14:00+00:00'}, 'followup')
        assert exe.fresh_publish_request(base) == renewed


@pytest.mark.parametrize('ready', [False, True])
def test_cc603_publish_waits_for_enabled_submit_and_never_clicks_disabled(ready):
    code = '''
const fs=require('node:fs');
const input={phase:'publish',destination:'substack_notes',posts:['Bound copy']};
const calls=[];let evaluation=0, snapshots=0;
const page={snapshot:async()=>({refs:[{role:'button',name:'Post',ref:++snapshots===1?'disabled-ref':'ready-ref'}]}),
 evaluateInPage:async()=>({value:[{count:1,matches:true},['Bound copy'],{marked:true}][evaluation++]}),
 waitForSelector:async(selector)=>{calls.push({wait:selector});return {matched:process.argv[1]==='true'};},
 click:async(ref)=>{calls.push({click:ref});}};
const run=new Function('input','page','return (async()=>{'+fs.readFileSync(process.argv[2],'utf8')+'})()');
run(input,page).then(result=>process.stdout.write(JSON.stringify({result,calls}))).catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(['node', '-e', code, str(ready).lower(), str(neo.STEPS)],
                            capture_output=True, text=True, timeout=10, check=True)
    observed = json.loads(result.stdout)
    assert ':not(:disabled)' in observed['calls'][0]['wait']
    assert [c['click'] for c in observed['calls'] if 'click' in c] == (['ready-ref'] if ready else [])
    assert observed['result']['status'] == ('CLICKED' if ready else 'FAILED_BEFORE_WRITE')


def test_cc603_exact_note_dialog_is_read_even_when_main_contains_only_the_background_feed():
    code = '''
const fs=require('node:fs');
global.location={href:'https://substack.com/@capitalchronicle/note/c-603'};
const link={innerText:'now',href:location.href,getAttribute:()=>null,querySelector:()=>null,getClientRects:()=>[{}]};
const owner={parentElement:null,querySelectorAll:selector=>selector==='a[href]'?[link]:[]};
const note={innerText:'Exact published correction and original link',getClientRects:()=>[{}],closest:()=>owner};
const otherLink={...link,href:'https://substack.com/@anotherauthor/note/c-999'};
const backgroundOwner={parentElement:null,querySelectorAll:selector=>selector==='a[href]'?[otherLink]:[]};
const background={innerText:'Unrelated background feed',getClientRects:()=>[{}],closest:()=>backgroundOwner};
global.document={querySelectorAll:selector=>selector==='.FeedProseMirror'?[background,note]:[]};
const input={phase:'readback',expected_identity:'@capitalchronicle'};
const page={evaluateInPage:async(fn,arg)=>({value:fn(arg)})};
const run=new Function('input','page','return (async()=>{'+fs.readFileSync(process.argv[1],'utf8')+'})()');
run(input,page).then(result=>process.stdout.write(JSON.stringify(result))).catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(['node', '-e', code, str(neo.STEPS)], capture_output=True, text=True, timeout=10, check=True)
    observed = json.loads(result.stdout)
    assert len(observed['notes']) == 1
    assert observed['notes'][0]['public_object_id'] == 'c-603'
    assert observed['notes'][0]['observed_text'] == 'Exact published correction and original link'


@pytest.mark.parametrize('destination',['x','substack_notes'])
@pytest.mark.parametrize('refusal',['NEO_COMPOSER_PAYLOAD_MISMATCH','NEO_REGISTERED_PROFILE_UNAVAILABLE'])
def test_minute_consumer_resumes_an_exact_unsent_composer_only_after_repair(tmp_path,monkeypatch,destination,refusal):
    from live_contentops.plan_call_cards_v1 import _ready_destinations
    store=copied_store(tmp_path);ids,value=message(store,destination)
    with endpoint(fault='composer') as (url,state):
        c,e=bound(store,tmp_path,value['work_item_id'],url);e.executor_revision='previous-installed-source'
        with monkeypatch.context() as patch:
            if refusal=='NEO_REGISTERED_PROFILE_UNAVAILABLE':
                patch.setattr(neo.NeoBrowserDriver,'perform',lambda self,packet:{'identity':{'authenticated':False,
                    'observed_identity':None,'observed_at_utc':datetime.now(timezone.utc).isoformat()},
                    'result':{'status':'FAILED_BEFORE_WRITE','definite_no_write':True,'stage':'BEFORE_PUBLISH_CLICK',
                        'reason_code':refusal,'safe_error_classification':'NEO_BEFOREUNLOAD_SNAPSHOT'}})
            first=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert first['status']=='DEFINITE_NO_WRITE' and not state['posts']
        dispatch=store.get_platform_dispatch(ids['dispatch_id'])
        assert e.repaired_prewrite_request(dispatch) is None
        assert neo.repaired_prewrite_request(store,dispatch)
    assert destination in _ready_destinations(store,{'key':value['work_item_id'],'kind':'run'})
    if refusal=='NEO_REGISTERED_PROFILE_UNAVAILABLE':
        # An older composer return may already have supplied the retained
        # reconciliation; the latest immutable no-write proof remains decisive.
        store.register_reconciliation(reconciliation_id=ids['reconciliation_id'],
            work_item_id=value['work_item_id'],status='NEO_COMPOSER_PREPARATION_FAILED')
    with endpoint() as (url,state):
        c,e=bound(store,tmp_path,value['work_item_id'],url)
        result=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert result['status']=='DISPATCH_CONFIRMED',result
        assert destination in state['posts']
        again=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert again['publish_called'] is False
        assert len([a for n,a in state['calls'] if n=='run' and '"phase": "publish"' in a['code']])==1


@pytest.mark.parametrize('uncertainty',['missing_return','clicked','write_performed'])
def test_repaired_prewrite_proof_never_releases_an_unobserved_or_clicked_action(tmp_path,monkeypatch,uncertainty):
    store=copied_store(tmp_path);ids,value=message(store,'x')
    with endpoint(fault='composer') as (url,state):
        c,e=bound(store,tmp_path,value['work_item_id'],url);e.executor_revision='old-source'
        c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        dispatch=store.get_platform_dispatch(ids['dispatch_id'])
        assert neo.repaired_prewrite_request(store,dispatch)
        original=store.get_outbox_message
        def changed(key):
            row=original(key)
            if row:
                packet=json.loads(row['payload']);result=packet.get('result',{})
                if result.get('native_tool_return_sha256'):
                    if uncertainty=='missing_return':return None
                    if uncertainty=='clicked':result['native_tool_observation']['dispatched_at_utc']='2026-11-11T05:00:00Z'
                    if uncertainty=='write_performed':result['public_write_performed']=True
                    return {**row,'payload':json.dumps(packet)}
            return row
        monkeypatch.setattr(store,'get_outbox_message',changed)
        assert neo.repaired_prewrite_request(store,dispatch) is None
        assert not state['posts']


def test_reopened_note_runs_the_repaired_transport_through_its_original_coordinator(tmp_path,monkeypatch):
    from live_contentops import neo_destination_handoff_v1 as handoff
    control=tmp_path/'suspended_routes.json';control.write_text('{}',encoding='utf-8')
    monkeypatch.setattr(handoff,'SUSPENDED_ROUTES_FILE',control)
    store=copied_store(tmp_path);ids,value=message(store,'substack_notes')
    with endpoint(fault='composer') as (url,state):
        c,e=bound(store,tmp_path,value['work_item_id'],url);e.executor_revision='old-source'
        failed=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert failed['status']=='DEFINITE_NO_WRITE',failed
    control.write_text(json.dumps({'substack_notes':'SUBSTACK_ACCOUNT_SUSPENDED'}),encoding='utf-8')
    c._settle_barred_browser_no_write(store.get_outbox_message(ids['message_id']))
    control.write_text('{}',encoding='utf-8')
    with endpoint() as (url,state):
        c,e=bound(store,tmp_path,value['work_item_id'],url)
        original=c.transport_runtime.publish
        def publish(**kwargs):
            try:
                return original(**kwargs)
            except ValueError as exc:
                pytest.fail('REPAIRED_NOTE_LOCAL_ERROR: '+str(exc))
        monkeypatch.setattr(c.transport_runtime,'publish',publish)
        result=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert result['status']=='DISPATCH_CONFIRMED',json.dumps(result)
        assert result['public_object_url']=='https://substack.com/@capitalchronicle/note/c-456'


def test_endpoint_names_a_preclaim_validation_failure_without_a_browser_action(tmp_path,monkeypatch):
    from live_contentops.neo_destination_handoff_v1 import NeoDestinationHandoff
    store=copied_store(tmp_path);ids,value=message(store,'substack_notes')
    with endpoint() as (url,state):
        c,e=bound(store,tmp_path,value['work_item_id'],url)
        def refused(request_hash):raise ValueError('NATIVE_NEO_EXACT_COORDINATOR_PENDING_DISPATCH_REQUIRED')
        monkeypatch.setattr(e,'begin',refused)
        result=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert result['status']=='DEFINITE_NO_WRITE',json.dumps(result)
        assert result['safe_error_classification']=='NATIVE_NEO_EXACT_COORDINATOR_PENDING_DISPATCH_REQUIRED'
        assert not any(name=='run' for name,args in state['calls'])


@pytest.mark.parametrize("plan_status, saved_return", [(False, False), (True, False), (True, True)])
def test_api_complete_parent_drains_its_exact_stored_request_without_rebuilding(tmp_path, monkeypatch,
                                                                              plan_status, saved_return):
    from live_contentops import plan_status_posts_v1

    monkeypatch.setattr(plan_status_posts_v1, "validate_status_post_intent", lambda *args, **kwargs: None)
    store=copied_store(tmp_path);ids,value=message(store,'x',plan_status=plan_status)
    c,e=bind_native_neo_coordinator(store,operation_id=value['work_item_id'],output_dir=tmp_path/'issued',
        native_invocation_id='earlier-agent',allow_publish=True)
    first=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
    packet=first['native_tool_request'];request_hash=packet['request']['request_sha256']
    original=e._get(request_hash,'request')
    store.register_outbox_message(message_id=value['work_item_id'],work_item_id=value['work_item_id'],
        destination='internal:plan-status-post',payload=json.dumps({'kind':'result','at_utc':datetime.now(timezone.utc).isoformat()}),
        status='PUBLISHED')
    with endpoint() as (url,state):
        if saved_return:
            _, automatic = bound(store, tmp_path, value['work_item_id'], url)
            assert automatic(packet['request'])['status'] == 'SUCCESS'
            assert store.get_platform_dispatch(ids['dispatch_id'])['status'] == 'NATIVE_NEO_TOOL_PENDING'
        result=neo.resume_stored_requests(store,client=neo.NeoMcpClient(url),output_root=tmp_path/'resumed')
        assert result['requests'][0]['status']=='RECONCILED_CONFIRMED',result
        assert result['requests'][0]['request_sha256']==request_hash
        assert e._get(request_hash,'request')==original
        assert store.get_outbox_message(value['work_item_id'])['status']=='PUBLISHED'
        count=len(state['calls'])
        again=neo.resume_stored_requests(store,client=neo.NeoMcpClient(url),output_root=tmp_path/'resumed')
        assert again['requests']==[]
        assert len(state['calls'])==count
        assert state['posts'].keys()=={'x'}
        assert sum(name == 'run' and '"phase": "publish"' in args.get('code', '') for name, args in state['calls']) == 1


def test_expired_claimed_step_leaves_minute_work_but_keeps_explicit_readback_without_another_click(tmp_path):
    store=copied_store(tmp_path);ids,value=message(store,'x')
    c,e=bind_native_neo_coordinator(store,operation_id=value['work_item_id'],output_dir=tmp_path/'issued',
        native_invocation_id='lost-agent',allow_publish=True)
    first=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
    request_hash=first['native_tool_request']['request']['request_sha256']
    e.begin(request_hash)
    store.register_outbox_message(message_id=value['work_item_id'],work_item_id=value['work_item_id'],
        destination='internal:plan-status-post',payload=json.dumps({'kind':'setup','at_utc':'2026-01-01T00:00:00Z'}),status='PUBLISHED')
    with endpoint() as (url,state):
        result=neo.resume_stored_requests(store,client=neo.NeoMcpClient(url),output_root=tmp_path/'resumed')
        assert result['requests']==[]
        assert store.get_outbox_message(value['work_item_id'])['status']=='SETTLED'
        c2,e2=bound(store,tmp_path,value['work_item_id'],url)
        explicit=c2.readback_existing_dispatch(ids['dispatch_id'])
        assert explicit['publish_called'] is False
        assert not state['posts']
        assert any(name=='run' and '"phase": "readback"' in args['code'] for name,args in state['calls'])


@pytest.mark.parametrize('historical_without_cause',[False,True])
def test_live_route_suspension_prevents_endpoint_calls_and_leaves_x_available(tmp_path,monkeypatch,historical_without_cause):
    from live_contentops import neo_destination_handoff_v1 as handoff
    control=tmp_path/'suspended_routes.json'
    control.write_text(json.dumps({'substack_notes':'SUBSTACK_ACCOUNT_SUSPENDED'}),encoding='utf-8')
    monkeypatch.setattr(handoff,'SUSPENDED_ROUTES_FILE',control)
    store=copied_store(tmp_path);ids,value=message(store,'substack_notes')
    with endpoint() as (url,state):
        c,_=bound(store,tmp_path,value['work_item_id'],url)
        if historical_without_cause:
            store.register_platform_dispatch(dispatch_id=ids['dispatch_id'],message_id=ids['message_id'],
                platform='substack_notes',status='DEFINITE_NO_WRITE')
            result=c._settle_barred_browser_no_write(store.get_outbox_message(ids['message_id']))
        else:
            result=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert result['status']=='DEFINITE_NO_WRITE',result
        assert result['reason_code']=='SUBSTACK_ACCOUNT_SUSPENDED'
        assert not state['calls']
        assert handoff._prohibited_write('x') is None
        control.write_text('{}', encoding='utf-8')
        result=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert result['status']=='DISPATCH_CONFIRMED',json.dumps({
            'outcome':result,'reconciliation':[r['status'] for r in store.get_reconciliations_for_work_item(value['work_item_id'])]},indent=2)
        assert result['public_object_url']=='https://substack.com/@capitalchronicle/note/c-456'
        c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        clicks=[args for name,args in state['calls'] if name=='run' and '"phase": "publish"' in args.get('code','')]
        assert len(clicks)==1


def test_reopening_suspended_route_never_retries_an_uncertain_note(tmp_path,monkeypatch):
    from live_contentops import neo_destination_handoff_v1 as handoff
    control=tmp_path/'suspended_routes.json'
    control.write_text('{}',encoding='utf-8')
    monkeypatch.setattr(handoff,'SUSPENDED_ROUTES_FILE',control)
    store=copied_store(tmp_path);ids,value=message(store,'substack_notes')
    store.register_platform_dispatch(dispatch_id=ids['dispatch_id'],message_id=ids['message_id'],
        platform='substack_notes',status='UNKNOWN_WRITE')
    store.set_outbox_status(ids['message_id'],'UNKNOWN_WRITE')
    with endpoint() as (url,state):
        c,_=bound(store,tmp_path,value['work_item_id'],url)
        result=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert result['status']=='UNKNOWN_WRITE',result
        assert not any(name=='run' and '"phase": "publish"' in args.get('code','') for name,args in state['calls'])


def test_existing_minute_record_keeps_exact_safe_drain_result(tmp_path):
    from live_contentops import plan_status_posts_v1 as posts
    request={'operation_id':'same-post','destination':'x','request_sha256':'a'*64,
        'status':'RECONCILED_CONFIRMED','native_payload':'never in the run record'}
    path=posts.record_run({'status':'OK','publication':{'status':'OK',
        'neo_stored_requests':{'status':'OK','requests':[request]}}},tmp_path)
    row=json.loads(path.read_text(encoding='utf-8'))
    assert row['neo_stored_requests']['requests']==[{k:v for k,v in request.items() if k!='native_payload'}]
    assert 'never in the run record' not in path.read_text(encoding='utf-8')


def test_own_task_beforeunload_finishes_navigation_without_duplicate_publish(tmp_path):
    store=copied_store(tmp_path);ids,value=message(store,'x')
    with endpoint(fault='beforeunload') as (url,state):
        c,_=bound(store,tmp_path,value['work_item_id'],url)
        result=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
        assert result['status']=='DISPATCH_CONFIRMED',result
        assert state['beforeunload_dismissed'] is True
        clicks=[a for n,a in state['calls'] if n=='run' and '"phase": "publish"' in a['code']]
        assert len(clicks)==1


def test_sse_transport_stops_at_matching_reply_without_waiting_for_stream_close():
    class Response:
        headers={'Content-Type':'text/event-stream'}
        closed=False
        def raise_for_status(self):pass
        def close(self):self.closed=True
        def iter_lines(self,**kw):
            yield 'data: '
            yield 'data: '+json.dumps({'jsonrpc':'2.0','id':1,'result':{'accepted':True}})
            pytest.fail('read beyond the matching SSE reply')
    response=Response()
    class Session:
        headers={}
        def post(self,*args,**kw):
            assert kw['stream'] is True
            return response
    client=neo.NeoMcpClient(session=Session())
    assert client.rpc('fixture')=={'accepted':True}
    assert response.closed is True


def test_covered_thread_editor_uses_neo_focus_and_types_only_bound_copy():
    class Client:
        def __init__(self):self.actions=[];self.actual=[];self.last_error={}
        def call(self,*args,**kwargs):return {}
        def wait(self,*args):pass
        def snapshot(self,page):return {'refs':[{'role':'textbox','name':'Post text','ref':'editor'}]}
        def run(self,page,phase):
            assert phase=='composer'
            return self.actual
        def act(self,page,kind,**values):
            self.actions.append((kind,values))
            if kind=='fill':
                self.last_error={'classification':'CONTROL_COVERED'}
                raise neo.NeoEndpointError('NEO_CONTROL_COVERED_ACT')
            if kind=='type':self.actual=[values['text']]
    client=Client()
    request={'destination':'x','native_payload':{'text':'The bound original call.'},'content_binding':{}}
    assert neo.NeoBrowserDriver(client).prepare(request,1)==['The bound original call.']
    assert client.actual==['The bound original call.']
    assert [kind for kind,_ in client.actions]==['fill','focus','press','type']
    assert all(kind!='click' for kind,_ in client.actions)


def test_notes_reply_uses_the_observed_editor_without_posting():
    class Client:
        def __init__(self): self.actions=[]
        def call(self,name,args):
            assert name=='navigate'
            assert args['url']=='https://substack.com/@capitalchronicle/note/c-123'
        def wait(self,*args): pass
        def snapshot(self,page):
            return {'refs':[{'role':'button','name':'Comment','ref':'comment'},
                {'role':'textbox','name':'Leave a reply...','ref':'reply'}]}
        def act(self,page,kind,**values): self.actions.append((kind,values))
    client=Client()
    request={'destination':'substack_notes','native_payload':{'text':'The original conditional call.'},
        'reply_parent':{'public_object_url':'https://substack.com/@capitalchronicle/note/c-123'}}
    assert neo.NeoBrowserDriver(client).prepare(request,1)==['The original conditional call.']
    assert client.actions==[('click',{'ref':'comment'}),('fill',{'ref':'reply','value':'The original conditional call.'})]


def test_loading_composer_observes_its_exact_editor_before_filling():
    class Client:
        def __init__(self): self.exposed=False;self.actions=[]
        def call(self,*args,**kwargs): return {}
        def wait(self,*args): pass
        def snapshot(self,page):
            return {'refs':[{'role':'textbox','name':'CC436 post text 0' if self.exposed else '', 'ref':'exact-editor'}]}
        def run(self,page,phase,**values):
            assert phase=='expose_composer' and values=={'destination':'x'}
            self.exposed=True
        def act(self,page,kind,**values): self.actions.append((kind,values))
    client=Client()
    request={'destination':'x','native_payload':{'text':'The frozen call.'}}
    assert neo.NeoBrowserDriver(client).prepare(request,1)==['The frozen call.']
    assert client.actions==[('fill',{'ref':'exact-editor','value':'The frozen call.'})]


def test_image_thread_uses_the_focused_add_post_button_and_retains_both_texts():
    class Client:
        def __init__(self):self.count=1;self.focus=None;self.filled={};self.uploads=[]
        def call(self,name,args):
            if name=='upload':self.uploads.extend(args['files'])
        def wait(self,*args):pass
        def snapshot(self,page):return {'refs':[
            {'role':'textbox','name':'Post text','ref':'editor-'+str(i)} for i in range(self.count)]+[
            {'role':'button','name':'Add post','ref':'add'}, {'role':'button','name':'Choose Files','ref':'upload'}]}
        def run(self,page,phase):
            assert phase=='add_post_focused'
            return {'focused':self.focus=='add'}
        def act(self,page,kind,**values):
            if kind=='click':pytest.fail('Image upload moved the Add post click point into Crop media')
            if kind=='focus':self.focus=values['ref']
            if kind=='press':
                assert self.focus=='add' and values['key']=='Enter';self.count+=1
            if kind=='fill':self.filled[values['ref']]=values['value']
    client=Client()
    request={'destination':'x','native_payload':{'posts':[{'text':'Bound lead.'},{'text':'Bound disclosure.'}]},
        'content_binding':{'media_manifest':[{'path':'own-media/card.png'}]}}
    assert neo.NeoBrowserDriver(client).prepare(request,1)==['Bound lead.','Bound disclosure.']
    assert client.filled=={'editor-0':'Bound lead.','editor-1':'Bound disclosure.'}
    assert client.uploads==['own-media/card.png']


def test_own_crop_dialog_is_cancelled_before_discarding_an_unsent_thread():
    class Client(neo.NeoMcpClient):
        def __init__(self):self.step=0;self.actions=[]
        def call(self,name,args):assert name=='snapshot'
        def snapshot(self,page):
            if self.step==0:return {'text':'dialog "Crop media"','refs':[{'role':'button','name':'Back','ref':'back'}]}
            if self.step==1:return {'url':'https://x.com/compose/post','refs':[{'role':'button','name':'Close','ref':'close'}]}
            return {'text':'alertdialog "Save post?"','refs':[{'role':'button','name':'Discard','ref':'discard'}]}
        def wait(self,*args):pass
        def run(self,page,phase):
            if phase=='dismiss_focused':return {'focused':True}
            assert phase=='composer';return ['Bound unsent copy']
        def act(self,page,kind,**kw):
            if kind=='focus':self.actions.append('focus-'+kw['ref']);return
            self.actions.append(kw.get('ref') or kw['key']);self.step+=1
    client=Client();client.clear_task_draft(1)
    assert client.actions==['back','focus-close','Enter','discard']


@pytest.mark.parametrize('author_verified',[True,False])
def test_note_reply_profile_alias_requires_the_exact_object_under_its_bound_handle(author_verified):
    text='The original conditional call remains in force.'
    alias='https://substack.com/profile/123-capital-chronicle/note/c-456'
    canonical='https://substack.com/@capitalchronicle/note/c-456'
    parent='https://substack.com/@capitalchronicle/note/c-123'
    class Client:
        def __init__(self):self.navigations=[]
        def call(self,name,args):
            assert name=='navigate'
            self.navigations.append(args['url'])
        def wait(self,*args):pass
        def run(self,page,phase,**kw):
            assert phase=='readback'
            url=(canonical if author_verified else alias) if len(self.navigations)>1 else alias
            return {'notes':[{'public_object_id':'c-456','public_object_url':url,'observed_text':text,'links':[]},
                {'public_object_id':'c-123','public_object_url':parent,'observed_text':'Original run','links':[]}]}
    client=Client()
    request={'destination':'substack_notes','entry_url':parent,'expected_identity':'@capitalchronicle',
        'request_sha256':'bound-request','native_payload':{'text':text},'content_binding':{},
        'reply_parent':{'public_object_id':'c-123','public_object_url':parent}}
    result=neo.NeoBrowserDriver(client).readback(request,1)
    assert client.navigations==[parent,alias]
    if author_verified:
        assert result['status']=='SUCCESS' and result['public_object_url']==canonical
        assert result['observed_reply_parent_id']=='c-123'
    else:
        assert result['status']=='READBACK_UNAVAILABLE' and result['reason_code']=='NEO_NOTE_AUTHOR_NOT_VERIFIED'


@pytest.mark.parametrize('destination,button',[('substack_notes','Post'),('x','Reply')])
def test_reply_validates_the_platforms_actual_submit_button(destination,button):
    # Run the production JS with the SDK/DOM observations from the live Notes
    # reply. Validation must find Post on Notes and Reply on X, without a click.
    code='''
const fs=require('node:fs');
const input={phase:'validate',destination:process.argv[1],reply_parent:{public_object_id:'parent'},posts:['Bound copy']};
const page={snapshot:async()=>({refs:[{role:'button',name:process.argv[2],ref:'submit'}]}),
 evaluateInPage:async()=>({value:{count:1,matches:true}}),click:async()=>{throw Error('unexpected publish')}};
const run=new Function('input','page','return (async()=>{'+fs.readFileSync(process.argv[3],'utf8')+'})()');
run(input,page).then(x=>process.stdout.write(JSON.stringify(x))).catch(e=>{console.error(e);process.exit(1)});
'''
    result=subprocess.run(['node','-e',code,destination,button,str(neo.STEPS)],capture_output=True,text=True,timeout=10,check=True)
    assert json.loads(result.stdout)=={'status':'PREPARED','post_count':1}


@pytest.mark.parametrize('destination',['x','substack_notes'])
@pytest.mark.parametrize('status',['DEFINITE_NO_WRITE','UNKNOWN_WRITE'])
def test_composer_preparation_does_not_mute_unrelated_posts_when_definitely_unsent(tmp_path,destination,status):
    store=copied_store(tmp_path);_,value=message(store,destination)
    c=Coordinator(store=store,transport_runtime=None)
    detail={'status':status,'safe_error_classification':'NEO_COMPOSER_PREPARATION_FAILED'}
    c._record_destination_day_failure(value,destination,detail)
    local = status == 'DEFINITE_NO_WRITE' or destination == 'x'
    assert (c._destination_day_failure(destination) is None) is local
    if not local:
        return
    # Preserve and interpret incidents made by the previously installed code.
    incident_id,_=c._destination_failure_key(destination)
    original=json.dumps(detail,sort_keys=True)
    store.register_incident(incident_id=incident_id,work_item_id=value['work_item_id'],
        severity='DISPATCH_FAILURE',description=original)
    with endpoint() as (url,state):
        c,e=bound(store,tmp_path,value['work_item_id'],url)
        result=c._dispatch_message(store.list_outbox_messages(destination=destination)[0],canonical_url=value['canonical_url'])
        assert result['status']=='DISPATCH_CONFIRMED',result
        assert destination in state['posts']
    with store.get_read_only_connection() as conn:
        assert conn.execute('SELECT description FROM incidents WHERE incident_id=?',(incident_id,)).fetchone()[0]==original


def test_minute_record_keeps_recovery_cause_instead_of_not_dispatched(tmp_path):
    from live_contentops.plan_status_posts_v1 import destination_causes,record_run
    outcome={'per_destination':{'x':{'status':'NOT_DISPATCHED'},
        'telegram':{'status':'DISPATCH_CONFIRMED'}},'recovery_preflight':{'per_destination':{
            'x':{'status':'SESSION_UNAVAILABLE','safe_error_classification':'EXACT_ACCOUNT_PROBE_FAILED'},
            'telegram':{'status':'UNKNOWN_WRITE'}}}}
    causes=destination_causes(outcome)
    assert causes=={'x':'EXACT_ACCOUNT_PROBE_FAILED'}
    path=record_run({'status':'OK','publication':{'posts':[{'key':'current','status':'PUBLISHING',
        'destination_causes':causes,'per_destination':{'x':'NOT_DISPATCHED'}}]}},tmp_path)
    recorded=json.loads(path.read_text(encoding='utf-8'))
    assert recorded['posts'][0]['destination_causes']=={'x':'EXACT_ACCOUNT_PROBE_FAILED'}


def test_existing_beforeunload_is_cleared_before_running_a_page_script():
    class Client(neo.NeoMcpClient):
        def __init__(self):self.actions=[]
        def call(self,name,args):
            assert name=='snapshot'
            self.last_error={'classification':'BEFOREUNLOAD'}
            raise neo.NeoEndpointError('NEO_BEFOREUNLOAD_SNAPSHOT')
        def act(self,page,kind,**kw):self.actions.append((page,kind))
        def snapshot(self,page):pytest.fail('SDK script attempted in a page with a blocking browser dialog')
    client=Client();client.clear_task_draft(1)
    assert client.actions==[(1,'dialog_accept')]


@pytest.mark.parametrize('settled',['DEFINITE_NO_WRITE','DISPATCH_CONFIRMED'])
def test_settled_no_write_readback_does_not_consume_the_next_minute_slot(tmp_path,settled):
    store=copied_store(tmp_path);ids,value=message(store,'substack_notes')
    c,e=bind_native_neo_coordinator(store,operation_id=value['work_item_id'],output_dir=tmp_path/'old-note',
        native_invocation_id='old-note',allow_publish=True)
    first=c._dispatch_message(store.get_outbox_message(ids['message_id']),canonical_url=value['canonical_url'])
    # An earlier read request can survive after its account route settles as a
    # definite no-write. It is retained, but is not an observable public object.
    c.readback_existing_dispatch(ids['dispatch_id'])
    store.set_dispatch_status(ids['dispatch_id'],settled)
    if settled=='DISPATCH_CONFIRMED':
        store.register_platform_dispatch(dispatch_id=ids['dispatch_id'],message_id=ids['message_id'],platform='substack_notes',
            status=settled,public_object_id='c-123',public_object_url='https://substack.com/@capitalchronicle/note/c-123')
        prior=store.get_reconciliations_for_work_item(value['work_item_id'])
        if prior:
            store.set_reconciliation_status(ids['reconciliation_id'],'RECONCILED_CONFIRMED')
        else:
            store.register_reconciliation(reconciliation_id=ids['reconciliation_id'],work_item_id=value['work_item_id'],status='RECONCILED_CONFIRMED')
    store.register_outbox_message(message_id=value['work_item_id'],work_item_id=value['work_item_id'],
        destination='internal:plan-status-post',payload=json.dumps({'kind':'result','at_utc':datetime.now(timezone.utc).isoformat()}),status='PUBLISHED')
    with endpoint() as (url,state):
        result=neo.resume_stored_requests(store,client=neo.NeoMcpClient(url),output_root=tmp_path/'resumed')
        assert result['requests']==[]
        assert not state['calls']
