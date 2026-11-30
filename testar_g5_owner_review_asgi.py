"""No-network synthetic ASGI transport tests for private Product-only G5 review."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.operations.g5_owner_review_asgi import G5ReviewAsgiApplication
from testar_g5_owner_review_http_contract import setup, TOKEN


def run(app, *, path="/v1/internal/g5-owner-review/status", method="GET",
        query=b"", body=b"", headers=None, scheme="https", chunks=None):
    config=app._review.config
    h=[
        (b"authorization",("Bearer "+TOKEN).encode()),
        (b"x-g5-product-role",b"admin"),
        (b"x-g5-product-tenant",config.expected_tenant_id.encode()),
        (b"x-g5-product-actor",b"synthetic_user"),
        (b"accept",b"application/json"),
    ]
    if method=="POST":h.append((b"content-type",b"application/json"))
    if headers is not None:h.extend(headers)
    if chunks is None:chunks=[body]
    events=[
        {"type":"http.request","body":part,"more_body":i<len(chunks)-1}
        for i,part in enumerate(chunks)
    ]
    recorded=[]
    async def receive():
        if not events:
            raise ValueError("unexpected read")
        return events.pop(0)
    async def send(message):
        recorded.append(message)
    scope={
        "type":"http","path":path,"method":method,
        "scheme":scheme,"root_path":"","query_string":query,
        "headers":h,
    }
    asyncio.run(app(scope,receive,send))
    assert len(recorded)==2
    assert recorded[0]["type"]=="http.response.start"
    assert recorded[1]["type"]=="http.response.body"
    content=recorded[1]["body"]
    response=json.loads(content)
    return recorded[0]["status"],response,recorded


def test_disabled_adapter_no_private_files_touched():
    with TemporaryDirectory() as path:
        service,files=setup(Path(path),enabled=False,actor="synthetic_user")
        app=G5ReviewAsgiApplication(service.config)
        code,body,_=run(app)
        assert code==404 and body["error"]=="G5_REVIEW_DISABLED"
        assert not service.config.session.exists()


def test_status_and_item_through_exact_product_transport_two_tenants():
    if os.name!="posix":return
    for alt in (False,True):
        with TemporaryDirectory() as path:
            service,files=setup(Path(path),alt=alt,actor="synthetic_user")
            app=G5ReviewAsgiApplication(service.config)
            code,status,wire=run(app)
            assert code==200 and status["status"]=="unapproved"
            assert status["counts"]["financial_total"]==1
            assert status["accounting_approved"] is False
            assert status["sql_executed"] is False
            assert b"no-store" in dict(wire[0]["headers"])[b"cache-control"]
            code,item,_=run(app,path="/v1/internal/g5-owner-review/item",
                query=b"kind=financial&index=0")
            assert code==200
            assert item["source"]
            assert item["kind"]=="financial"
            assert item["accounting_approved"] is False
            code,physical,_=run(app,path="/v1/internal/g5-owner-review/item",
                query=b"kind=physical&index=0")
            assert code==200 and physical["decision"]["physical_options_unapproved"]


def test_post_explicit_draft_write_then_old_revision_is_blocked():
    if os.name!="posix":return
    with TemporaryDirectory() as path:
        service,files=setup(Path(path),actor="synthetic_user")
        app=G5ReviewAsgiApplication(service.config)
        _,initial,_=run(app)
        data={
            "kind":"financial","index":0,
            "expected_revision":initial["revision"],
            "decision":{"classification":"STRUCTURAL","destinations":[]},
        }
        raw=json.dumps(data).encode()
        code,saved,_=run(app,path="/v1/internal/g5-owner-review/decision",
            method="POST",body=raw)
        assert code==200 and saved["status"]=="draft_saved"
        assert saved["audit_sequence"]==1
        assert saved["sql_executed"] is False
        code,conflict,_=run(app,path="/v1/internal/g5-owner-review/decision",
            method="POST",body=raw)
        assert code==409 and conflict["status"]=="blocked"
        code,current,_=run(app)
        assert code==200
        assert current["counts"]["financial_classified"]==1


def test_malformed_queries_duplicates_and_untrusted_methods_fail_closed():
    if os.name!="posix":return
    with TemporaryDirectory() as path:
        service,files=setup(Path(path),actor="synthetic_user")
        app=G5ReviewAsgiApplication(service.config)
        base="/v1/internal/g5-owner-review/item"
        for query in (
            b"kind=financial&index=0&index=1",
            b"kind=financial&index=0&path=%2Fetc%2Fpasswd",
            b"kind=financial&index=-1",
            b"kind=financial&index=000",
            b"kind=physical&index=abc",
        ):
            code,body,_=run(app,path=base,query=query)
            assert code==400
        code,body,_=run(app,path=base,query=b"kind=financial&index=0",
            headers=[(b"authorization",b"Bearer "+TOKEN.encode())])
        assert code==400
        code,body,_=run(app,method="POST")
        assert code==404
        code,body,_=run(app,path=base,query=b"kind=financial&index=0",
            headers=[(b"cookie",b"credential=untrusted")])
        assert code==400
        assert not service.config.session.exists()


def test_insecure_transport_bodies_and_unapproved_input_never_commit():
    if os.name!="posix":return
    with TemporaryDirectory() as path:
        service,files=setup(Path(path),actor="synthetic_user")
        app=G5ReviewAsgiApplication(service.config)
        code,body,_=run(app,scheme="http")
        assert code==403
        code,body,_=run(app,path="/v1/internal/g5-owner-review/item",
            query=b"kind=financial&index=0",body=b"bad-data")
        assert code==400
        code,body,_=run(app,path="/v1/internal/g5-owner-review/decision",
            method="POST",body=b"z"*9000)
        assert code==400
        code,body,_=run(app,path="/v1/internal/g5-owner-review/decision",
            method="POST",body=b'{"accounting_approved":true}')
        assert code==409 or code==400
        code,body,_=run(app,path="/v1/internal/g5-owner-review/decision",
            method="POST",body=b"not json")
        assert code==400
        assert not service.config.session.exists()


def test_duplicate_json_keys_are_rejected_before_financial_draft_write():
    if os.name!="posix":return
    with TemporaryDirectory() as path:
        service,files=setup(Path(path),actor="synthetic_user")
        app=G5ReviewAsgiApplication(service.config)
        _,current,_=run(app)
        body=(
            '{"kind":"financial","kind":"physical","index":0,'
            '"expected_revision":"'+current["revision"]+'",'
            '"decision":{"classification":"STRUCTURAL","destinations":[]}}'
        ).encode("ascii")
        code,response,_=run(app,path="/v1/internal/g5-owner-review/decision",
            method="POST",body=body)
        assert code==400
        assert not service.config.session.exists()


def test_chunked_post_rejected_for_extra_non_json_fields():
    if os.name!="posix":return
    with TemporaryDirectory() as path:
        service,files=setup(Path(path),actor="synthetic_user")
        app=G5ReviewAsgiApplication(service.config)
        _,initial,_=run(app)
        data=json.dumps({
            "kind":"financial","index":0,
            "expected_revision":initial["revision"],
            "decision":{"classification":"STRUCTURAL","destinations":[]},
            "sql_executed":True,
        }).encode()
        code,body,_=run(app,path="/v1/internal/g5-owner-review/decision",
            method="POST",chunks=[data[:35],data[35:]])
        assert code==400
        assert not service.config.session.exists()


def test_identity_and_unsigned_export_asgi_wire_never_auto_approves():
    if os.name!="posix":return
    with TemporaryDirectory() as path:
        service,_=setup(Path(path),actor="synthetic_user")
        app=G5ReviewAsgiApplication(service.config)
        route="/v1/internal/g5-owner-review/item"
        code,item,_=run(app,path=route,query=b"kind=identity&index=0")
        assert code==200 and item["source"]["authenticated_reviewer_id"]=="synthetic_user"
        assert item["decision"]["tenant_id"] is None
        export="/v1/internal/g5-owner-review/export-unsigned"
        code,body,_=run(app,path=export,method="POST",
            body=json.dumps({"expected_revision":item["revision"]}).encode())
        assert code==409 and body["sql_executed"] is False
        code,body,_=run(app,path=export,method="POST",
            body=json.dumps({"expected_revision":item["revision"],"accounting_approved":True}).encode())
        assert code==400
        code,body,_=run(app,path=export,method="GET")
        assert code==404
        assert not service.config.session.exists()



def test_node_fetch_transport_metadata_and_content_length():
    if os.name!="posix":return
    with TemporaryDirectory() as path:
        service,_=setup(Path(path),actor="synthetic_user")
        app=G5ReviewAsgiApplication(service.config)
        # Header names and ordinary values observed from Node fetch with
        # cache=no-store and explicit Product BFF credentials.
        metadata=[
            (b"host",b"review.test.internal"),
            (b"accept-encoding",b"gzip, deflate, br"),
            (b"accept-language",b"*"),
            (b"cache-control",b"no-cache"),
            (b"connection",b"keep-alive"),
            (b"pragma",b"no-cache"),
            (b"sec-fetch-mode",b"cors"),
            (b"user-agent",b"node"),
        ]
        code,initial,_=run(app,headers=metadata)
        assert code==200 and initial["accounting_approved"] is False
        raw=json.dumps({
            "kind":"financial","index":0,
            "expected_revision":initial["revision"],
            "decision":{"classification":"STRUCTURAL","destinations":[]},
        }).encode()
        route="/v1/internal/g5-owner-review/decision"
        for bad in (
            (b"content-length",b"0"),
            (b"content-length",b"8193"),
            (b"content-length",b"+1"),
            (b"origin",b"https://untrusted.invalid"),
            (b"cookie",b"x=y"),
            (b"x-forwarded-for",b"127.0.0.1"),
            (b"x-forwarded-proto",b"https"),
            (b"transfer-encoding",b"chunked"),
        ):
            code,_,_=run(app,path=route,method="POST",body=raw,
                headers=metadata+[bad])
            assert code==400,bad
        for key,value in (
            (b"connection",b"authorization"),
            (b"cache-control",b"public"),
            (b"sec-fetch-mode",b"navigate"),
            (b"user-agent",b"bad\x00value"),
        ):
            altered=[(k,value if k==key else v) for k,v in metadata]
            code,_,_=run(app,headers=altered)
            assert code==400,key
        assert not service.config.session.exists()
        code,saved,_=run(app,path=route,method="POST",body=raw,
            headers=metadata+[(b"content-length",str(len(raw)).encode())])
        assert code==200 and saved["status"]=="draft_saved"
        assert saved["sql_executed"] is False
        assert saved["accounting_approved"] is False



def test_private_https_launcher_real_node_transport_with_synthetic_sources():
    if os.name!="posix":return
    import contextlib
    import http.client
    import io
    import shutil
    import socket
    import ssl
    import subprocess
    import threading
    import time
    import uvicorn
    from scripts.operations.g5_owner_review_private_server import (
        load_launch, main, preflight,
    )

    openssl=shutil.which("openssl")
    node=shutil.which("node")
    if not openssl or not node:
        if os.environ.get("GITHUB_ACTIONS")=="true":
            raise AssertionError("CI requires openssl and Node for actual TLS integration")
        print("SKIP actual HTTPS/Node integration: local executables unavailable")
        return

    with TemporaryDirectory() as d:
        root=Path(d)
        service,files=setup(root,actor="synthetic_user")
        cfg=service.config
        cert=root/"fixture-cert.pem"
        key=root/"fixture-key.pem"
        subprocess.run([
            openssl,"req","-x509","-newkey","rsa:2048","-nodes",
            "-keyout",str(key),"-out",str(cert),"-days","1",
            "-subj","/CN=127.0.0.1","-addext","subjectAltName=IP:127.0.0.1",
        ],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=20)
        cert.chmod(0o600)
        key.chmod(0o600)
        bearer=root/"fixture-bearer"
        bearer.write_text(TOKEN,encoding="ascii")
        bearer.chmod(0o600)
        launch_file=root/"launch.json"
        sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        sock.bind(("127.0.0.1",0))
        port=sock.getsockname()[1]
        values={
            "enabled":True,"manifest":str(cfg.manifest),
            "source_version_sha256":cfg.version_sha256,
            "packet":str(cfg.packet),"p3":str(cfg.p3),
            "session":str(cfg.session),"tenant_id":cfg.expected_tenant_id,
            "actor_id":cfg.expected_actor_id,"token_file":str(bearer),
            "tls_certificate":str(cert),"tls_private_key":str(key),"port":port,
        }
        def write_config(obj):
            launch_file.write_text(json.dumps(obj),encoding="utf-8")
            launch_file.chmod(0o600)
        try:
            # Default CLI action validates but does not start a listener.
            for invalid in (
                {**values,"enabled":False},
                {**values,"host":"0.0.0.0"},
                {**values,"port":80},
                {**values,"tls_private_key":str(cert)},
            ):
                write_config(invalid)
                stdout=io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    code=main(["--config",str(launch_file)])
                assert code==1
                assert TOKEN not in stdout.getvalue()
                assert "PRIVATE_REVIEW_PREFLIGHT_BLOCKED" in stdout.getvalue()
                assert not cfg.session.exists()
            write_config(values)
            stdout=io.StringIO()
            with contextlib.redirect_stdout(stdout):
                assert main(["--config",str(launch_file)])==0
            pre=json.loads(stdout.getvalue())
            assert pre["serving_requested"] is False
            assert pre["counts"]["financial_total"]==1
            assert pre["sql_executed"] is False
            assert TOKEN not in stdout.getvalue()
            launch=load_launch(launch_file)
            config,progress=preflight(launch)
            assert config.host=="127.0.0.1" and not config.proxy_headers
            assert not config.access_log and config.ws=="none"
            assert progress["session_actions"]==0 and not cfg.session.exists()
            server=uvicorn.Server(config)
            thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
            thread.start()
            deadline=time.monotonic()+10
            while not server.started and thread.is_alive() and time.monotonic()<deadline:
                time.sleep(.025)
            assert server.started,"isolated TLS test server failed to start"
            try:
                # Use the native Node fetch transport (not hand-built ASGI
                # headers) and a trusted test certificate. No external network.
                script=r"""
const origin = process.env.REVIEW_FIXTURE_URL;
const base = origin + '/v1/internal/g5-owner-review/';
const headers = {
  authorization: 'Bearer ' + process.env.REVIEW_FIXTURE_BEARER,
  'x-g5-product-role': 'admin',
  'x-g5-product-tenant': process.env.REVIEW_FIXTURE_TENANT,
  'x-g5-product-actor': 'synthetic_user', accept: 'application/json'
};
async function go() {
  const get = await fetch(base+'status',{headers,cache:'no-store',redirect:'error'});
  if(get.status!==200) throw Error('status:'+get.status);
  const p=await get.json();
  if(p.accounting_approved!==false||p.sql_executed!==false||p.pending_indices.financial[0]!==0) throw Error('invalid status');
  const wrong=await fetch(base+'status',{headers:{...headers,'x-g5-product-tenant':'other_synthetic'},cache:'no-store'});
  if(wrong.status!==403) throw Error('tenant boundary');
  const item=await fetch(base+'item?kind=financial&index=0',{headers,cache:'no-store'});
  if(item.status!==200) throw Error('item:'+item.status);
  const record=await item.json();
  if(record.kind!=='financial'||record.index!==0) throw Error('item mismatch');
  const save=await fetch(base+'decision',{
    method:'POST',headers:{...headers,'content-type':'application/json'},
    cache:'no-store',redirect:'error',
    body:JSON.stringify({kind:'financial',index:0,expected_revision:p.revision,
      decision:{classification:'STRUCTURAL',destinations:[]}})
  });
  if(save.status!==200) throw Error('save:'+save.status);
  const draft=await save.json();
  if(draft.accounting_approved!==false||draft.sql_executed!==false||draft.pending_indices.financial.length!==0) throw Error('invalid draft');
  const replay=await fetch(base+'decision',{
    method:'POST',headers:{...headers,'content-type':'application/json'},
    cache:'no-store',body:JSON.stringify({kind:'financial',index:0,expected_revision:p.revision,
      decision:{classification:'UNRESOLVED',destinations:[]}})
  });
  if(replay.status!==409) throw Error('stale revision');
  console.log('TLS_NODE_REVIEW_OK');
}
go().catch(e=>{ console.error(e.message); process.exitCode=1; });
"""
                env=dict(os.environ)
                env.pop("NODE_TLS_REJECT_UNAUTHORIZED",None)
                env["NODE_EXTRA_CA_CERTS"]=str(cert)
                env["REVIEW_FIXTURE_URL"]="https://127.0.0.1:"+str(port)
                env["REVIEW_FIXTURE_BEARER"]=TOKEN
                env["REVIEW_FIXTURE_TENANT"]=cfg.expected_tenant_id
                result=subprocess.run([node,"-e",script],env=env,text=True,
                                      capture_output=True,timeout=20)
                assert result.returncode==0,result.stderr
                assert result.stdout.strip()=="TLS_NODE_REVIEW_OK"
                assert cfg.session.exists()
                state=json.loads(cfg.session.read_text())
                assert state["workbook"]["accounting_approved"] is False
                assert state["workbook"]["financial_sql_executed"] is False
            finally:
                server.should_exit=True
                thread.join(timeout=10)
                assert not thread.is_alive(),"TLS test listener failed to stop"
        finally:
            sock.close()

if __name__=="__main__":
    tests=sorted((key,fn) for key,fn in globals().items() if key.startswith("test_") and callable(fn))
    for name,fn in tests:
        fn()
        print("PASS",name)
    print("TOTAL_TESTS",len(tests))
