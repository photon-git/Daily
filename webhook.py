"""
飞书 Webhook 服务
接收飞书消息 → 解析 → 出图 → 回传
支持：日报（默认）、周报（文字含"周报"或"每周政策"）
"""

import os, sys, json, time, requests
from pathlib import Path
from threading import Lock
from uuid import uuid4
from openai import APITimeoutError
from fastapi import FastAPI, Request, Response, BackgroundTasks
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bots.daily.parser       import parse_daily_report
from bots.daily.renderer     import render_daily_png
from bots.weekly.parser      import parse_weekly_report
from bots.weekly.renderer    import render_weekly_png
from bots.province.parser    import parse_xlsx
from bots.province.renderer  import render_province_png
from bots.elec_week.parser   import parse_elec_week
from bots.elec_week.renderer import render_elec_week_png
from bots.elec_load.parser      import parse_elec_load
from bots.elec_load.renderer    import render_elec_load_png
from bots.marketing.generator   import generate_marketing_docx
from bots.marketing.template_store import get_template_path, save_template
from bots.weekly_daily.docx_parser import parse_weekly_docx as parse_weekly_daily_docx
from bots.weekly_daily.renderer    import render_weekly_png as render_weekly_daily_png

app = FastAPI()

# 日报机器人凭证
APP_ID     = os.environ.get("FEISHU_APP_ID",     "")
APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "")

# 周报机器人凭证（单独应用）
WEEKLY_APP_ID     = os.environ.get("FEISHU_WEEKLY_APP_ID",     APP_ID)
WEEKLY_APP_SECRET = os.environ.get("FEISHU_WEEKLY_APP_SECRET", APP_SECRET)

# 省份周榜机器人凭证（单独应用）
PROVINCE_APP_ID     = os.environ.get("FEISHU_PROVINCE_APP_ID",     "")
PROVINCE_APP_SECRET = os.environ.get("FEISHU_PROVINCE_APP_SECRET", "")

# 电量周度数据机器人凭证（单独应用）
ELEC_APP_ID     = os.environ.get("FEISHU_ELEC_APP_ID",     "")
ELEC_APP_SECRET = os.environ.get("FEISHU_ELEC_APP_SECRET", "")

# 迎峰度夏负荷机器人凭证
ELEC_LOAD_APP_ID     = os.environ.get("FEISHU_ELEC_LOAD_APP_ID",     "")
ELEC_LOAD_APP_SECRET = os.environ.get("FEISHU_ELEC_LOAD_APP_SECRET", "")

# 营销基本情况机器人凭证
MARKETING_APP_ID     = os.environ.get("FEISHU_MARKETING_APP_ID",     "")
MARKETING_APP_SECRET = os.environ.get("FEISHU_MARKETING_APP_SECRET", "")

# 周日报机器人凭证
WEEKLY_DAILY_APP_ID     = os.environ.get("FEISHU_WEEKLY_DAILY_APP_ID",     "")
WEEKLY_DAILY_APP_SECRET = os.environ.get("FEISHU_WEEKLY_DAILY_APP_SECRET", "")

# 去重
_processed: dict = {}
_DEDUP_TTL = 300
_RENDER_LOCK = Lock()  # Matplotlib 不能在多个群任务中同时修改全局画布。
_PROJECT_DIR = Path(__file__).resolve().parent
_TEMP_WORKSPACE = _PROJECT_DIR.parent if os.name == 'nt' else _PROJECT_DIR
POSTER_TEMP_ROOT = Path(os.environ.get('POSTER_TEMP_ROOT', str(_TEMP_WORKSPACE / '_temp' / 'poster_jobs')))

def _is_processed(msg_id: str, mode: str = "daily") -> bool:
    key = f"{mode}:{msg_id}"
    now = time.time()
    expired = [k for k, v in _processed.items() if now - v > _DEDUP_TTL]
    for k in expired: del _processed[k]
    if key in _processed: return True
    _processed[key] = now
    return False

def _feishu_result(response, operation):
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict):
        raise ValueError(f'{operation}：飞书返回格式异常')
    if result.get('code', 0) != 0:
        raise ValueError(f'{operation}失败（飞书代码 {result.get("code")}）：{str(result.get("msg", "未知错误"))[:160]}')
    return result


def get_token(weekly=False, province=False, elec=False, elec_load=False, marketing=False, weekly_daily=False):
    if marketing:
        aid, asc = MARKETING_APP_ID, MARKETING_APP_SECRET
    elif elec_load:
        aid, asc = ELEC_LOAD_APP_ID, ELEC_LOAD_APP_SECRET
    elif elec:
        aid, asc = ELEC_APP_ID, ELEC_APP_SECRET
    elif province:
        aid, asc = PROVINCE_APP_ID, PROVINCE_APP_SECRET
    elif weekly_daily:
        aid, asc = WEEKLY_DAILY_APP_ID, WEEKLY_DAILY_APP_SECRET
    elif weekly:
        aid, asc = WEEKLY_APP_ID, WEEKLY_APP_SECRET
    else:
        aid, asc = APP_ID, APP_SECRET
    r = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": aid, "app_secret": asc}, timeout=10)
    token = _feishu_result(r, '获取机器人凭证').get('tenant_access_token')
    if not token:
        raise ValueError('未获取到机器人凭证，请检查对应飞书应用配置')
    return token

def upload_image(img_path: str, token: str) -> str:
    with open(img_path, "rb") as f:
        r = requests.post(
            "https://open.feishu.cn/open-apis/im/v1/images",
            headers={"Authorization": f"Bearer {token}"},
            data={"image_type": "message"},
            files={"image": ("image.png", f, "image/png")},
            timeout=30)
    result = _feishu_result(r, '上传图片')
    key = result.get('data', {}).get('image_key')
    if not key:
        raise ValueError('飞书上传结果没有 image_key')
    return key

def upload_file(file_path: str, token: str, file_name: str = None) -> str:
    """上传文件到飞书，返回 file_key"""
    name = file_name or os.path.basename(file_path)
    with open(file_path, "rb") as f:
        r = requests.post(
            "https://open.feishu.cn/open-apis/im/v1/files",
            headers={"Authorization": f"Bearer {token}"},
            data={"file_type": "docx", "file_name": name},
            files={"file": (name, f, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            timeout=30)
    result = r.json()
    print(f"[upload_file] status={r.status_code} response={result}")
    return result.get("data", {}).get("file_key", "")

def send_file(chat_id: str, file_key: str, token: str):
    requests.post(
        "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"receive_id": chat_id, "msg_type": "file",
              "content": json.dumps({"file_key": file_key})},
        timeout=10)

def send_message(chat_id: str, msg_type: str, content: dict, token: str):
    response = requests.post(
        "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"receive_id": chat_id, "msg_type": msg_type, "content": json.dumps(content)},
        timeout=10)
    return _feishu_result(response, '发送消息')

def _cleanup_old_images(out_dir: str, keep: int = 3):
    """只保留最新的 keep 张图片"""
    pngs = sorted(
        [os.path.join(out_dir, f) for f in os.listdir(out_dir) if f.endswith('.png')],
        key=os.path.getmtime)
    for f in pngs[:-keep]:
        try: os.remove(f)
        except: pass

def _is_weekly(text: str) -> bool:
    keywords = ["周报", "每周政策", "每周信息", "weekly"]
    return any(kw in text[:20] for kw in keywords)

def _is_elec_week(text: str) -> bool:
    keywords = ["采集电量", "售电量", "周电量", "电量周"]
    return any(kw in text[:50] for kw in keywords)

def _run_once(fn, *args, **kwargs):
    """串行绘图；等待过久时反馈繁忙，渲染失败只重试一次。"""
    if not _RENDER_LOCK.acquire(timeout=30):
        raise TimeoutError('等待绘图资源超时')
    try:
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            print(f"[retry] 首次失败: {e}，1秒后重试")
            time.sleep(1)
            return fn(*args, **kwargs)
    finally:
        _RENDER_LOCK.release()


def process_in_background(text: str, chat_id: str, mode: str = "daily"):
    job_id = uuid4().hex
    started = time.monotonic()
    token, job_dir = None, None
    stage = '获取机器人凭证'
    credentials = {'weekly': mode == 'weekly', 'elec': mode == 'elec_week', 'elec_load': mode == 'elec_load'}
    def checkpoint(name):
        nonlocal stage
        stage = name
        print(f'[poster {job_id} mode={mode}] {stage} elapsed={time.monotonic()-started:.1f}s', flush=True)
    try:
        handlers = {
            'daily': (parse_daily_report, render_daily_png),
            'elec_load': (parse_elec_load, render_elec_load_png),
            'elec_week': (parse_elec_week, render_elec_week_png),
            'weekly': (parse_weekly_report, render_weekly_png),
        }
        if mode not in handlers:
            raise ValueError('不支持的海报类型')
        checkpoint(stage)
        token = get_token(**credentials)
        if mode in ('daily', 'elec_load'):
            # HTTP 回调已确认后才在后台获取凭证及发送提示，避免飞书重试回调。
            send_message(chat_id, 'text', {'text': '⚙️ 正在解析并生成图片，请稍候；解析超时或失败会在本群提示。'}, token)
        checkpoint('解析数据')
        parse, render = handlers[mode]
        data = parse(text)
        checkpoint('准备绘图')
        POSTER_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        job_dir = POSTER_TEMP_ROOT / job_id
        job_dir.mkdir()
        checkpoint('绘图排版')
        out_path = str(job_dir / f'{mode}.png')
        rendered = _run_once(render, data, output_path=out_path)
        paths = rendered if isinstance(rendered, (tuple, list)) else (rendered,)
        for path in paths:
            if not path:
                continue
            checkpoint('上传图片')
            key = upload_image(path, token)
            if not key:
                raise ValueError('飞书图片上传结果为空')
            checkpoint('发送图片')
            send_message(chat_id, 'image', {'image_key': key}, token)
        checkpoint('完成')
    except Exception as exc:
        import traceback
        print(f'[poster {job_id} mode={mode}] failed stage={stage} elapsed={time.monotonic()-started:.1f}s\n{traceback.format_exc()}', flush=True)
        if isinstance(exc, (TimeoutError, APITimeoutError, requests.Timeout)):
            detail = '等待超时，请稍后重试；若反复出现，请联系管理员检查服务日志。'
        elif isinstance(exc, ValueError):
            detail = str(exc)
        else:
            detail = f'服务异常（{type(exc).__name__}），请联系管理员查看日志。'
        try:
            # 成功与异常回传都使用当前机器人的凭证，不能退回日报机器人。
            token = token or get_token(**credentials)
            send_message(chat_id, 'text', {'text': f'❌ {stage}失败：{detail}\n处理编号：{job_id[:12]}'}, token)
        except Exception:
            print(f'[poster {job_id}] failed to deliver error notice\n{traceback.format_exc()}', flush=True)
    finally:
        if job_dir is not None:
            # 只清理本任务新建的普通文件，不遍历链接或不明子目录。
            if job_dir.parent.resolve() == POSTER_TEMP_ROOT.resolve() and not job_dir.is_symlink() and not getattr(job_dir, 'is_junction', lambda: False)():
                try:
                    for child in job_dir.iterdir():
                        if child.is_file() or child.is_symlink():
                            child.unlink()
                    job_dir.rmdir()
                    try:
                        POSTER_TEMP_ROOT.rmdir()
                    except OSError:
                        pass
                except OSError as cleanup_error:
                    print(f'[poster {job_id}] cleanup failed: {cleanup_error}', flush=True)



def process_file_in_background(file_key: str, msg_id: str, chat_id: str):
    """下载飞书文件 → 解析 Word → 出图（使用周报机器人凭证）"""
    out_path = None
    tmp_docx = None
    try:
        token   = get_token(weekly=True)
        print(f"[file bg] token={'ok' if token else 'EMPTY'} file_key={file_key}")
        out_dir = os.path.join(os.path.dirname(__file__), "output")
        os.makedirs(out_dir, exist_ok=True)

        url = f"https://open.feishu.cn/open-apis/im/v1/messages/{msg_id}/resources/{file_key}"
        print(f"[file bg] 下载 {url}")
        r = requests.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            params={"type": "file"}, timeout=30)
        print(f"[file bg] 下载状态={r.status_code} 大小={len(r.content)}")
        if r.status_code != 200:
            print(f"[file bg] 下载失败 body={r.text[:200]}")
            send_message(chat_id, "text", {"text": f"❌ 文件下载失败({r.status_code})"}, token)
            return

        tmp_docx = os.path.join(out_dir, f"tmp_{file_key}.docx")
        with open(tmp_docx, "wb") as f:
            f.write(r.content)

        from bots.weekly.docx_parser import parse_weekly_docx
        data     = parse_weekly_docx(tmp_docx)
        ts       = datetime.now().strftime('%Y%m%d%H%M%S')
        out_path = os.path.join(out_dir, f"weekly_{ts}.png")
        paths    = _run_once(render_weekly_png, data, output_path=out_path)
        for p in (paths if isinstance(paths, tuple) else (paths,)):
            if not p: continue
            key = upload_image(p, token)
            if key:
                send_message(chat_id, "image", {"image_key": key}, token)
            else:
                send_message(chat_id, "text", {"text": "❌ 图片上传失败"}, token)
            if os.path.exists(p): os.remove(p)
        _cleanup_old_images(out_dir, keep=3)

    except Exception as e:
        import traceback
        err_detail = traceback.format_exc()
        print(f"[file error] {err_detail}")
        try: send_message(chat_id, "text", {"text": f"❌ 解析失败：{str(e)}"}, get_token(weekly=True))
        except: pass
    finally:
        if tmp_docx and os.path.exists(tmp_docx):
            os.remove(tmp_docx)


def process_province_in_background(file_key: str, msg_id: str, chat_id: str, file_name: str = ""):
    """下载飞书 xlsx 文件 → 解析 → 出图 → 回传"""
    out_path = None
    tmp_xlsx = None
    try:
        token   = get_token(province=True)
        out_dir = os.path.join(os.path.dirname(__file__), "output")
        os.makedirs(out_dir, exist_ok=True)

        url = f"https://open.feishu.cn/open-apis/im/v1/messages/{msg_id}/resources/{file_key}"
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"},
                         params={"type": "file"}, timeout=30)
        print(f"[province] 下载状态={r.status_code} 大小={len(r.content)}")
        if r.status_code != 200:
            send_message(chat_id, "text", {"text": f"❌ 文件下载失败({r.status_code})"}, token)
            return

        tmp_xlsx = os.path.join(out_dir, f"tmp_{file_key}.xlsx")
        with open(tmp_xlsx, "wb") as f:
            f.write(r.content)

        data     = parse_xlsx(tmp_xlsx, date_range="")  # date_range 从原始文件名提取
        # 用原始文件名提取日期，tmp 文件名里没有日期信息
        from bots.province.parser import _extract_date_range
        date_range = _extract_date_range(file_name) if file_name else ""
        data["date_range"] = date_range
        ts       = datetime.now().strftime('%Y%m%d%H%M%S')
        out_path = os.path.join(out_dir, f"province_{ts}.png")
        _run_once(render_province_png, data, output_path=out_path)

        image_key = upload_image(out_path, token)
        if image_key:
            send_message(chat_id, "image", {"image_key": image_key}, token)
        else:
            send_message(chat_id, "text", {"text": "❌ 图片上传失败"}, token)
        _cleanup_old_images(out_dir, keep=3)

    except Exception as e:
        import traceback
        print(f"[province error] {traceback.format_exc()}")
        try: send_message(chat_id, "text", {"text": f"❌ 生成失败：{str(e)}"}, get_token(province=True))
        except: pass
    finally:
        if tmp_xlsx and os.path.exists(tmp_xlsx):
            os.remove(tmp_xlsx)
        if out_path and os.path.exists(out_path):
            try: os.remove(out_path)
            except: pass


def process_weekly_daily_file(file_key: str, msg_id: str, chat_id: str):
    """下载 docx → 自动检测日报/周报 → 出图 → 回传两张图"""
    out_path = None
    tmp_docx = None
    try:
        token   = get_token(weekly_daily=True)
        out_dir = os.path.join(os.path.dirname(__file__), "output")
        os.makedirs(out_dir, exist_ok=True)

        url = f"https://open.feishu.cn/open-apis/im/v1/messages/{msg_id}/resources/{file_key}"
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"},
                         params={"type": "file"}, timeout=30)
        print(f"[weekly_daily] 下载状态={r.status_code} 大小={len(r.content)}")
        if r.status_code != 200:
            send_message(chat_id, "text", {"text": f"❌ 文件下载失败({r.status_code})"}, token)
            return

        tmp_docx = os.path.join(out_dir, f"tmp_wd_{file_key}.docx")
        with open(tmp_docx, "wb") as f:
            f.write(r.content)

        data      = parse_weekly_daily_docx(tmp_docx)
        rtype     = data.get("report_type", "weekly")
        ts        = datetime.now().strftime('%Y%m%d%H%M%S')
        out_path  = os.path.join(out_dir, f"weekly_daily_{ts}.png")
        paths     = _run_once(render_weekly_daily_png, data, output_path=out_path)

        for p in (paths if isinstance(paths, tuple) else (paths,)):
            if not p: continue
            key = upload_image(p, token)
            if key:
                send_message(chat_id, "image", {"image_key": key}, token)
            else:
                send_message(chat_id, "text", {"text": "❌ 图片上传失败"}, token)
            if os.path.exists(p): os.remove(p)
        _cleanup_old_images(out_dir, keep=3)

    except Exception as e:
        import traceback
        print(f"[weekly_daily error] {traceback.format_exc()}")
        try: send_message(chat_id, "text", {"text": f"❌ 解析失败：{str(e)}"}, get_token(weekly_daily=True))
        except: pass
    finally:
        if tmp_docx and os.path.exists(tmp_docx):
            os.remove(tmp_docx)


def process_marketing_template(file_key: str, msg_id: str, chat_id: str):
    """下载 docx → 保存为该群模板"""
    try:
        token = get_token(marketing=True)
        r = requests.get(
            f"https://open.feishu.cn/open-apis/im/v1/messages/{msg_id}/resources/{file_key}",
            headers={"Authorization": f"Bearer {token}"},
            params={"type": "file"}, timeout=30)
        if r.status_code != 200:
            send_message(chat_id, "text", {"text": f"❌ 文件下载失败({r.status_code})"}, token)
            return
        save_template(chat_id, r.content)
        send_message(chat_id, "text", {"text": "✅ 模板已更新，下次 @ 我发送电力电量内容即可生成新版 Word。"}, token)
    except Exception as e:
        import traceback; print(f"[marketing template error] {traceback.format_exc()}")
        try: send_message(chat_id, "text", {"text": f"❌ 模板保存失败：{str(e)}"}, get_token(marketing=True))
        except: pass


def process_marketing_text(text: str, chat_id: str):
    """用文字内容替换电力电量段落，回传新 Word"""
    out_path = None
    try:
        token    = get_token(marketing=True)
        out_dir  = os.path.join(os.path.dirname(__file__), "output")
        os.makedirs(out_dir, exist_ok=True)
        ts       = datetime.now().strftime('%Y%m%d%H%M%S')
        out_path = os.path.join(out_dir, f"marketing_{ts}.docx")

        # 按换行拆成多段
        paragraphs = [p.strip() for p in text.split('\n') if p.strip()]
        if not paragraphs:
            send_message(chat_id, "text", {"text": "❌ 未检测到有效文字内容"}, token)
            return

        tmpl = get_template_path(chat_id)
        generate_marketing_docx(paragraphs, base_docx_path=tmpl, output_path=out_path)

        file_key = upload_file(out_path, token, f"营销专业基本情况_{ts}.docx")
        if file_key:
            send_file(chat_id, file_key, token)
        else:
            send_message(chat_id, "text", {"text": "❌ 文件上传失败"}, token)
    except Exception as e:
        import traceback; print(f"[marketing text error] {traceback.format_exc()}")
        try: send_message(chat_id, "text", {"text": f"❌ 生成失败：{str(e)}"}, get_token(marketing=True))
        except: pass
    finally:
        if out_path and os.path.exists(out_path):
            try: os.remove(out_path)
            except: pass


@app.post("/webhook")
async def webhook_daily(request: Request, background_tasks: BackgroundTasks):
    return await _handle_webhook(request, background_tasks, mode="daily")

@app.post("/webhook/weekly")
async def webhook_weekly(request: Request, background_tasks: BackgroundTasks):
    return await _handle_webhook(request, background_tasks, mode="weekly")

@app.post("/webhook/province")
async def webhook_province(request: Request, background_tasks: BackgroundTasks):
    return await _handle_webhook(request, background_tasks, mode="province")

@app.post("/webhook/elec_week")
async def webhook_elec_week(request: Request, background_tasks: BackgroundTasks):
    return await _handle_webhook(request, background_tasks, mode="elec_week")

@app.post("/webhook/elec_load")
async def webhook_elec_load(request: Request, background_tasks: BackgroundTasks):
    """迎峰度夏最大用电负荷情况机器人"""
    return await _handle_webhook(request, background_tasks, mode="elec_load")

@app.post("/webhook/marketing")
async def webhook_marketing(request: Request, background_tasks: BackgroundTasks):
    """营销专业基本情况机器人"""
    return await _handle_webhook(request, background_tasks, mode="marketing")

@app.post("/webhook/weekly_daily")
async def webhook_weekly_daily(request: Request, background_tasks: BackgroundTasks):
    """周日报机器人（自动识别日报/周报）"""
    return await _handle_webhook(request, background_tasks, mode="weekly_daily")

async def _handle_webhook(request: Request, background_tasks: BackgroundTasks, mode: str):
    body = await request.json()

    if body.get("type") == "url_verification":
        return {"challenge": body.get("challenge")}

    event = body.get("event", {})
    if body.get("header", {}).get("event_type") != "im.message.receive_v1":
        return Response("ok")

    msg     = event.get("message", {})
    chat_id = msg.get("chat_id", "")
    msg_id  = msg.get("message_id", "")

    if _is_processed(msg_id, mode): return Response("ok")

    sender = event.get("sender", {})
    if sender.get("sender_type") == "app": return Response("ok")

    # 只允许群消息，私聊直接忽略
    if msg.get("chat_type") != "group": return Response("ok")

    mentions = event.get("message", {}).get("mentions", [])
    msg_type = msg.get("message_type", "")

    # 文件消息路由
    if msg_type == "file":
        try:
            content   = json.loads(msg.get("content", "{}"))
            file_key  = content.get("file_key", "")
            file_name = content.get("file_name", "") or ""
            print(f"[file] mode={mode} file_key={file_key} file_name={file_name}")
            if not file_key:
                pass
            elif mode == "weekly_daily" and (file_name.lower().endswith(".docx") or not file_name):
                token = get_token(weekly_daily=True)
                send_message(chat_id, "text", {"text": "⚙️ 正在解析文档并生成图片，请稍候..."}, token)
                background_tasks.add_task(process_weekly_daily_file, file_key, msg_id, chat_id)
            elif mode == "marketing" and (file_name.lower().endswith(".docx") or not file_name):
                # 保存为该群模板
                token = get_token(marketing=True)
                send_message(chat_id, "text", {"text": "⚙️ 正在更新模板，请稍候..."}, token)
                background_tasks.add_task(
                    process_marketing_template, file_key, msg_id, chat_id)
            elif file_name.lower().endswith(".xlsx") or file_name.lower().endswith(".xls"):
                token = get_token(province=True)
                send_message(chat_id, "text", {"text": "⚙️ 正在解析数据并生成周榜图片，请稍候..."}, token)
                background_tasks.add_task(process_province_in_background, file_key, msg_id, chat_id, file_name)
            elif file_name.lower().endswith(".docx") or not file_name:
                token = get_token(weekly=True)
                send_message(chat_id, "text", {"text": "⚙️ 正在解析文档并生成图片，请稍候..."}, token)
                background_tasks.add_task(process_file_in_background, file_key, msg_id, chat_id)
        except Exception as ex:
            print(f"[file] 解析消息异常: {ex}")
        return Response("ok")

    # weekly / province 路由只处理文件，文字消息一律忽略
    # weekly / province 路由只处理文件，文字消息忽略
    if mode in ("weekly", "province", "weekly_daily"): return Response("ok")

    # 文字消息：需要 @ 机器人
    if not mentions: return Response("ok")

    if msg_type == "text":
        try:
            text = json.loads(msg.get("content", "{}")).get("text", "").strip()
            if "@" in text:
                text = text.split(">")[-1].strip() if ">" in text else text
            # 清除残留的 @_user_xxx 占位符
            import re as _re
            text = _re.sub(r'@[_a-zA-Z0-9]+', '', text).strip()
        except:
            return Response("ok")
        if not text: return Response("ok")
        if mode in ('daily', 'elec_load'):
            background_tasks.add_task(process_in_background, text, chat_id, mode)
            return Response('ok', status_code=200)
        elif mode == "elec_week":
            tok = get_token(elec=True)
        elif mode == "marketing":
            tok = get_token(marketing=True)
            send_message(chat_id, "text", {"text": "⚙️ 正在生成 Word 文档，请稍候..."}, tok)
            background_tasks.add_task(process_marketing_text, text, chat_id)
            return Response("ok", status_code=200)
        else:
            tok = get_token(weekly=False)
        send_message(chat_id, "text", {"text": "⚙️ 正在解析并生成图片，请稍候..."}, tok)
        background_tasks.add_task(process_in_background, text, chat_id, mode)

    return Response("ok", status_code=200)


@app.get("/")
async def health():
    return {"status": "ok", "service": "daily-forecast-webhook"}

