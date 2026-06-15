import os
import json
import re
import requests
from datetime import datetime
from flask import Flask, request, abort
import gspread
from google.oauth2.service_account import Credentials

app = Flask(__name__)

# ─── Config ───────────────────────────────────────────────────
LINE_ACCESS_TOKEN  = os.environ.get("LINE_ACCESS_TOKEN")
LINE_CHANNEL_SECRET = os.environ.get("LINE_CHANNEL_SECRET")
ANTHROPIC_API_KEY  = os.environ.get("ANTHROPIC_API_KEY")
SPREADSHEET_ID     = os.environ.get("SPREADSHEET_ID")
GOOGLE_CREDS_JSON  = os.environ.get("GOOGLE_CREDS_JSON")

# ─── Google Sheets ────────────────────────────────────────────
def get_sheet(name):
    creds_dict = json.loads(GOOGLE_CREDS_JSON)
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    creds  = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    client = gspread.authorize(creds)
    ss     = client.open_by_key(SPREADSHEET_ID)
    try:
        return ss.worksheet(name)
    except:
        ws = ss.add_worksheet(title=name, rows=1000, cols=10)
        return ws

def ensure_header(ws, headers):
    if ws.row_count == 0 or not ws.row_values(1):
        ws.append_row(headers)

# ─── Webhook ──────────────────────────────────────────────────
@app.route("/webhook", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        return "FinBot OK", 200

    body   = request.get_json()
    events = body.get("events", [])
    for event in events:
        if event.get("type") == "message":
            handle_message(event)
    return "OK", 200

# ─── Message handler ──────────────────────────────────────────
def handle_message(event):
    msg      = event.get("message", {})
    reply_tk = event.get("replyToken")
    source   = event.get("source", {})
    sender   = get_sender_name(source.get("userId", ""))

    if msg.get("type") == "image":
        image_bytes = get_line_image(msg["id"])
        result = read_receipt_ai(image_bytes, sender)
        reply(reply_tk, result)
        return

    if msg.get("type") != "text":
        return

    text  = msg.get("text", "").strip()
    lower = text.lower()

    if lower in ["สรุป", "summary"]:
        reply(reply_tk, get_summary()); return
    if lower in ["ก้อน", "budget"]:
        reply(reply_tk, get_budgets()); return
    if lower in ["ช่วยเหลือ", "help"]:
        reply(reply_tk, get_help()); return
    if lower.startswith("ลบ "):
        reply(reply_tk, delete_transaction(text[3:].strip())); return
    if lower.startswith("ก้อน ") and not lower.startswith("ก้อนเงิน"):
        reply(reply_tk, set_budget(text[5:].strip())); return
    if lower.startswith("ถาม "):
        reply(reply_tk, ask_claude(text[4:].strip())); return
    if lower.startswith("ย้อนหลัง"):
        reply(reply_tk, get_history()); return

    parsed = parse_transaction(text)
    if parsed:
        result = save_transaction(parsed, sender)
        reply(reply_tk, result)

# ─── Parser ───────────────────────────────────────────────────
def parse_transaction(text):
    # รายรับ: +15000 เงินเดือน
    m = re.match(r"^\+(\d+(?:\.\d+)?)\s*(.+)$", text)
    if m:
        return {"type":"income","amount":float(m.group(1)),"description":m.group(2).strip(),
                "category":guess_category(m.group(2),"income")}

    # รายจ่าย: อาหาร 50 หรือ 50 อาหาร
    m = re.match(r"^(.+?)\s+(\d+(?:\.\d+)?)$", text) or re.match(r"^(\d+(?:\.\d+)?)\s+(.+)$", text)
    if m:
        g1, g2 = m.group(1), m.group(2)
        try:
            amount = float(g1); desc = g2.strip()
        except:
            try:
                amount = float(g2); desc = g1.strip()
            except:
                return None
        if amount <= 0 or amount > 1000000:
            return None
        return {"type":"expense","amount":amount,"description":desc,
                "category":guess_category(desc,"expense")}
    return None

def guess_category(text, tx_type):
    text = text.lower()
    if tx_type == "income":
        if any(w in text for w in ["เงินเดือน","salary","เดือน"]): return "เงินเดือน"
        if any(w in text for w in ["ลงทุน","หุ้น","กำไร","ปันผล"]): return "ลงทุน"
        return "รายรับอื่นๆ"
    if any(w in text for w in ["อาหาร","กิน","ข้าว","กาแฟ","ชา","ร้าน","food"]): return "อาหาร"
    if any(w in text for w in ["รถ","แท็กซี่","grab","น้ำมัน","bts","mrt","เดินทาง"]): return "เดินทาง"
    if any(w in text for w in ["เช่า","ค่าบ้าน","ไฟ","น้ำ","อินเทอร์เน็ต","โทรศัพท์"]): return "สาธารณูปโภค"
    if any(w in text for w in ["ของใช้","สบู่","แชมพู","ผงซักฟอก","tops","lotus"]): return "ของใช้"
    if any(w in text for w in ["หมอ","ยา","โรงพยาบาล","สุขภาพ"]): return "สุขภาพ"
    if any(w in text for w in ["หนัง","เที่ยว","บันเทิง","คอนเสิร์ต"]): return "บันเทิง"
    if any(w in text for w in ["เสื้อ","กางเกง","รองเท้า","ช้อปปิ้ง"]): return "ช้อปปิ้ง"
    return "อื่นๆ"

# ─── Save transaction ─────────────────────────────────────────
def save_transaction(data, sender):
    ws = get_sheet("Transactions")
    ensure_header(ws, ["ID","Date","Type","Category","Description","Amount","By"])
    tx_id = "TX" + datetime.now().strftime("%f")[:6]
    date  = datetime.now().strftime("%Y-%m-%d")
    ws.append_row([tx_id, date, data["type"], data["category"],
                   data["description"], data["amount"], sender])

    budget_info = get_budget_status(data["category"]) if data["type"] == "expense" else ""
    emoji = "💰" if data["type"] == "income" else "💸"
    sign  = "+" if data["type"] == "income" else "-"
    msg   = f"{emoji} บันทึกแล้ว [{tx_id}]\n{data['description']} {sign}฿{data['amount']:,.0f}\nหมวด: {data['category']} · โดย {sender}"
    if budget_info:
        msg += f"\n\n{budget_info}"
    return msg

# ─── Budget ───────────────────────────────────────────────────
def get_budget_status(category):
    budgets = get_budget_data()
    matched = next((b for b in budgets if b["category"] == category or b["keyword"] in category), None)
    if not matched:
        return ""
    spent  = get_spent_this_month(matched["category"])
    remain = matched["budget"] - spent
    pct    = min(100, int(spent / matched["budget"] * 100)) if matched["budget"] > 0 else 0
    bar    = make_bar(pct)
    status = "⚠️ เกินงบ" if remain < 0 else "⚡ ใกล้หมด" if remain < matched["budget"] * 0.2 else "✅"
    return f"{status} ก้อน{matched['name']}\n{bar} {pct}%\nเหลือ ฿{max(0,remain):,.0f} จาก ฿{matched['budget']:,.0f}"

def set_budget(text):
    m = re.match(r"^(.+?)\s+(\d+(?:\.\d+)?)$", text)
    if not m:
        return "รูปแบบไม่ถูกต้องครับ\nตัวอย่าง: ก้อน กิน 3000"
    name   = m.group(1).strip()
    amount = float(m.group(2))
    ws     = get_sheet("Budgets")
    ensure_header(ws, ["Name","Category","Budget","Keyword"])
    records = ws.get_all_values()
    for i, row in enumerate(records[1:], start=2):
        if row[0] == name:
            ws.update_cell(i, 3, amount)
            return f'✅ อัปเดตก้อน "{name}" เป็น ฿{amount:,.0f} แล้วครับ'
    cat = guess_category(name, "expense")
    ws.append_row([name, cat, amount, name])
    return f'✅ สร้างก้อน "{name}" ฿{amount:,.0f} แล้วครับ\nจะเริ่มนับรายจ่ายหมวด "{cat}"'

def get_budgets():
    budgets = get_budget_data()
    if not budgets:
        return "ยังไม่มีก้อนเงินครับ\nสร้างได้เลย เช่น: ก้อน กิน 3000"
    msg = "💼 ก้อนเงินทั้งหมด\n" + "─"*20 + "\n"
    for b in budgets:
        spent  = get_spent_this_month(b["category"])
        remain = b["budget"] - spent
        pct    = min(100, int(spent/b["budget"]*100)) if b["budget"] > 0 else 0
        bar    = make_bar(pct)
        status = "⚠️" if remain < 0 else "⚡" if remain < b["budget"]*0.2 else "✅"
        msg += f"\n{status} {b['name']}\n{bar} {pct}%\nเหลือ ฿{max(0,remain):,.0f} / ฿{b['budget']:,.0f}\n"
    return msg

def get_budget_data():
    ws   = get_sheet("Budgets")
    rows = ws.get_all_values()
    if len(rows) <= 1:
        return []
    return [{"name":r[0],"category":r[1],"budget":float(r[2] or 0),"keyword":r[3] or r[0]}
            for r in rows[1:] if r[0]]

def get_spent_this_month(category):
    month = datetime.now().strftime("%Y-%m")
    txs   = get_transactions_this_month(month)
    return sum(t["amount"] for t in txs if t["type"]=="expense" and t["category"]==category)

def get_transactions_this_month(month):
    ws   = get_sheet("Transactions")
    rows = ws.get_all_values()
    if len(rows) <= 1:
        return []
    return [{"date":r[1],"type":r[2],"category":r[3],"description":r[4],"amount":float(r[5] or 0),"by":r[6]}
            for r in rows[1:] if r[1].startswith(month)]

# ─── Summary ──────────────────────────────────────────────────
def get_summary():
    month = datetime.now().strftime("%Y-%m")
    txs   = get_transactions_this_month(month)
    income  = sum(t["amount"] for t in txs if t["type"]=="income")
    expense = sum(t["amount"] for t in txs if t["type"]=="expense")
    balance = income - expense
    sr      = int((income-expense)/income*100) if income > 0 else 0
    month_th = datetime.now().strftime("%B %Y")
    msg  = f"📊 สรุปเดือนนี้\n{'─'*22}\n"
    msg += f"💰 รายรับ:  ฿{income:,.0f}\n"
    msg += f"💸 รายจ่าย: ฿{expense:,.0f}\n"
    msg += f"💵 คงเหลือ: ฿{balance:,.0f}\n"
    msg += f"📈 ออม: {sr}% {'🎉' if sr>=20 else '👍' if sr>=10 else '⚠️'}\n"
    msg += f"📝 {len(txs)} รายการ\n"
    budgets = get_budget_data()
    if budgets:
        msg += "\n💼 ก้อนเงิน\n"
        for b in budgets:
            spent  = get_spent_this_month(b["category"])
            remain = b["budget"] - spent
            status = "⚠️" if remain < 0 else "⚡" if remain < b["budget"]*0.2 else "✅"
            msg += f"{status} {b['name']}: เหลือ ฿{max(0,remain):,.0f}\n"
    return msg

# ─── History ──────────────────────────────────────────────────
def get_history():
    ws   = get_sheet("Transactions")
    rows = ws.get_all_values()
    if len(rows) <= 1:
        return "ยังไม่มีข้อมูลครับ"
    by_month = {}
    for r in rows[1:]:
        m = r[1][:7]
        if m not in by_month:
            by_month[m] = {"income":0,"expense":0}
        if r[2] == "income":
            by_month[m]["income"] += float(r[5] or 0)
        else:
            by_month[m]["expense"] += float(r[5] or 0)
    months = sorted(by_month.keys(), reverse=True)[:6]
    msg = "📅 ย้อนหลัง 6 เดือน\n" + "─"*22 + "\n"
    for m in months:
        s   = by_month[m]
        bal = s["income"] - s["expense"]
        msg += f"{m}: {'✅' if bal>=0 else '⚠️'} ฿{bal:,.0f}\n"
        msg += f"  +฿{s['income']:,.0f} / -฿{s['expense']:,.0f}\n"
    return msg

# ─── Delete ───────────────────────────────────────────────────
def delete_transaction(tx_id):
    ws   = get_sheet("Transactions")
    rows = ws.get_all_values()
    for i, r in enumerate(rows[1:], start=2):
        if r[0] == tx_id:
            desc = r[4]; amount = r[5]
            ws.delete_rows(i)
            return f"🗑 ลบรายการ {tx_id} แล้วครับ\n({desc} ฿{amount})"
    return f"ไม่พบรายการ ID: {tx_id}"

# ─── Ask Claude ───────────────────────────────────────────────
def ask_claude(question):
    ws      = get_sheet("Transactions")
    rows    = ws.get_all_values()
    recent  = "\n".join([f"{r[1]} {'+' if r[2]=='income' else '-'}฿{r[5]} {r[3]} ({r[4]}) โดย{r[6]}"
                         for r in rows[-30:] if len(r) > 6]) or "ยังไม่มี"
    budgets = get_budget_data()
    budget_text = "\n".join([f"{b['name']}: งบ฿{b['budget']:,.0f} ใช้ไป฿{get_spent_this_month(b['category']):,.0f}"
                              for b in budgets]) or "ยังไม่มี"
    prompt = f"ข้อมูลการเงินครอบครัว:\n\nก้อนเงิน:\n{budget_text}\n\nรายการล่าสุด:\n{recent}\n\nคำถาม: {question}"
    try:
        res = requests.post("https://api.anthropic.com/v1/messages",
            headers={"x-api-key":ANTHROPIC_API_KEY,"anthropic-version":"2023-06-01","Content-Type":"application/json"},
            json={"model":"claude-sonnet-4-6","max_tokens":512,
                  "system":"คุณเป็น AI ที่ปรึกษาการเงินครอบครัว ตอบเป็นภาษาไทย กระชับ ไม่เกิน 5 บรรทัด",
                  "messages":[{"role":"user","content":prompt}]})
        data = res.json()
        if "error" in data:
            return f"❌ {data['error']['message']}"
        return "🤖 " + data["content"][0]["text"]
    except Exception as e:
        return f"❌ เกิดข้อผิดพลาด: {str(e)}"

# ─── Read receipt ─────────────────────────────────────────────
def read_receipt_ai(image_bytes, sender):
    if not image_bytes:
        return "❌ ดึงรูปไม่ได้ครับ"
    import base64
    b64 = base64.b64encode(image_bytes).decode()
    try:
        res = requests.post("https://api.anthropic.com/v1/messages",
            headers={"x-api-key":ANTHROPIC_API_KEY,"anthropic-version":"2023-06-01","Content-Type":"application/json"},
            json={"model":"claude-sonnet-4-6","max_tokens":512,
                  "system":'อ่านใบเสร็จและตอบเป็น JSON เท่านั้น: {"description":"ชื่อร้าน","amount":ตัวเลข,"category":"หมวด","items":["รายการ1"]}',
                  "messages":[{"role":"user","content":[
                      {"type":"image","source":{"type":"base64","media_type":"image/jpeg","data":b64}},
                      {"type":"text","text":"อ่านใบเสร็จนี้"}]}]})
        data   = res.json()
        parsed = json.loads(data["content"][0]["text"])
        tx     = {"type":"expense","amount":parsed["amount"],
                  "description":parsed["description"],"category":parsed.get("category","อื่นๆ")}
        saved  = save_transaction(tx, sender)
        msg    = "📷 อ่านใบเสร็จแล้ว\n"
        items  = parsed.get("items",[])
        if items:
            msg += "\n".join(items[:4]) + "\n"
        return msg + "\n" + saved
    except Exception as e:
        return f"❌ อ่านใบเสร็จไม่ได้: {str(e)}"

# ─── Line helpers ─────────────────────────────────────────────
def get_line_image(message_id):
    try:
        res = requests.get(f"https://api-data.line.me/v2/bot/message/{message_id}/content",
                           headers={"Authorization":f"Bearer {LINE_ACCESS_TOKEN}"})
        return res.content
    except:
        return None

def get_sender_name(user_id):
    try:
        res  = requests.get(f"https://api.line.me/v2/bot/profile/{user_id}",
                            headers={"Authorization":f"Bearer {LINE_ACCESS_TOKEN}"})
        return res.json().get("displayName","ไม่ทราบชื่อ")
    except:
        return "ไม่ทราบชื่อ"

def reply(reply_token, text):
    requests.post("https://api.line.me/v2/bot/message/reply",
        headers={"Authorization":f"Bearer {LINE_ACCESS_TOKEN}","Content-Type":"application/json"},
        json={"replyToken":reply_token,"messages":[{"type":"text","text":str(text)[:4999]}]})

def make_bar(pct):
    filled = round(pct/10)
    return "█"*filled + "░"*(10-filled)

def get_help():
    return """🤖 FinBot ช่วยเหลือ
──────────────────────
💸 บันทึกรายจ่าย:
  อาหาร 50
  ค่าแท็กซี่ 120

💰 บันทึกรายรับ:
  +15000 เงินเดือน

📷 ถ่ายรูปใบเสร็จ:
  ส่งรูปใน Group เลย

💼 ก้อนเงิน:
  ก้อน กิน 3000
  ก้อน (ดูทั้งหมด)

📊 ดูข้อมูล:
  สรุป
  ย้อนหลัง
  ลบ TX123456

🤖 ถาม AI:
  ถาม เหลือพอไหม"""

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
