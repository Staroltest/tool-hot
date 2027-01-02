#!/usr/bin/env python3
"""HOT 站点生成器：拉取 RSS -> 去重 -> 链接解析到工具本身 -> 工具收录门
-> 规则打分 -> 生成静态站。

只用 Python 标准库（urllib + xml.etree），不依赖任何外部包，也不依赖
大模型 API 或数据库；数据层就是 data/ 下的 JSON 文件。

流水线（参考 AIHOT 的信息架构：采集 -> 判重 -> 评分 -> 精选 -> 日报，
但全部落成静态文件，供 GitHub Pages 托管、定时任务驱动更新）：
  1. 拉取 sources.json 里的公开 RSS/Atom 与 JSON API（只读标题+摘要+链接，不转载全文）
  2. 按规范化链接去重，与 data/store.json 里的本地历史合并（增量更新；store.json 不推送）；
     链接解析到工具本身（Product Hunt 跟随 /r/p/ 跳转，Reddit 取正文 [link] 外链；
     Ignlab 走 /api/v1/listings，url 字段直接就是工具官网）
  3. 工具站收录门：只收点开就能用的工具网站，文章/新闻/博客/帖子/仓库页/
     目录页一律拦下；再规则打分（时间新鲜度 + 信源分级 + 主题关键词，config.json 可调）
  4. 产出 data/hot.json（热点榜 Top 20）、data/days/（按天分块）与 index.html
  5. 带 --daily 时额外产出 data/daily.json 与 daily.html（当日日报）

可选 LLM 打分：只有同时设置 HOT_LLM_API_KEY、HOT_LLM_BASE_URL、
HOT_LLM_MODEL 三个环境变量时才启用；任何失败都静默回退到规则分，
且绝不把 Key 写进代码、配置或输出文件。
"""

import argparse
import hashlib
import html
import http.client
import json
import os
import re
import shutil
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

CST = timezone(timedelta(hours=8))
UA = {"User-Agent": "HOTBot/1.0"}

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ANALYTICS = "<!-- Cloudflare Web Analytics --><script type='module' src='https://static.cloudflareinsights.com/beacon.min.js' data-cf-beacon='{\"token\": \"45ad8fc57fc1481caa995c5bcdeb9072\"}'></script><!-- End Cloudflare Web Analytics -->"  # Cloudflare Web Analytics 统计代码
CLARITY = """<script type="text/javascript">(function(c,l,a,r,i,t,y){c[a]=c[a]||function(){(c[a].q=c[a].q||[]).push(arguments)};t=l.createElement(r);t.async=1;t.src="https://www.clarity.ms/tag/"+i;y=l.getElementsByTagName(r)[0];y.parentNode.insertBefore(t,y);})(window, document, "clarity", "script", "zfumqwq0k0");</script>"""


# ---------------------------------------------------------------- 工具函数

def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data, compact=False):
    # 写 JSON（原子替换）。compact=True 时写紧凑单行，省体积（分块数据与 hot.json 用）。
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if compact:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def strip_html(text):
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def shorten(text, limit=200):
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


SENT_END = "。！？.!?"
CLAUSE_END = "，、；：,;:；"
CLOSE_CHARS = "）】」』\"'”’"


def complete_para(text, limit=1500):
    """把一段摘要收成完整的一段话：不超过 limit，以句末标点收尾，不加省略号。
    详情页导读/正文摘要用：不允许截断到半句、末尾挂 …。
    已在限制内且以句末标点结尾的原样返回；否则退到 limit 内最后一个完整句；
    无完整句时退到最后一个分句标点；再无则硬截（仍不加 …）。"""
    text = (text or "").strip()
    if not text:
        return ""
    if text.endswith("…"):
        text = text[:-1].rstrip()
    if not text:
        return ""
    if len(text) <= limit and text[-1] in SENT_END:
        return text
    cut = text[:limit] if len(text) > limit else text
    best = -1
    for i, ch in enumerate(cut):
        if ch not in SENT_END:
            continue
        # ASCII 句点夹在数字之间是版本号/小数（如 4.8），不是句末
        if ch == "." and i > 0 and i + 1 < len(cut) \
                and cut[i - 1].isdigit() and cut[i + 1].isdigit():
            continue
        j = i + 1
        while j < len(cut) and cut[j] in CLOSE_CHARS:
            j += 1
        best = j
    if best > 0:
        return cut[:best].rstrip()
    for i in range(len(cut) - 1, -1, -1):
        if cut[i] in CLAUSE_END:
            return cut[:i + 1].rstrip()
    return cut.rstrip()


def norm_link(link):
    """去 fragment 与 utm_* 追踪参数，供去重用。"""
    link = (link or "").strip().split("#")[0]
    if "?" in link:
        base, qs = link.split("?", 1)
        kept = [p for p in qs.split("&") if p and not p.lower().startswith("utm_")]
        link = base + ("?" + "&".join(kept) if kept else "")
    return link.rstrip("/")


def parse_date(text):
    """RSS 的 RFC 2822 与 Atom 的 ISO 8601 都接受；失败返回 None。"""
    if not text:
        return None
    text = text.strip()
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def fmt_cst(dt):
    return dt.astimezone(CST).strftime("%m月%d日 %H:%M")


def fmt_cst_en(dt):
    """English twin of fmt_cst: 'Nov 14, 15:02' (CST)."""
    return dt.astimezone(CST).strftime("%b %d, %H:%M")


def fmt_gen_en(dt):
    """English generation timestamp: 'November 14, 2026, 15:02' (CST)."""
    return dt.astimezone(CST).strftime("%B %d, %Y, %H:%M")


def local_name(tag):
    return tag.rsplit("}", 1)[-1]


# ---------------------------------------------------------------- 工具站收录门（2026-11-16 起：只收能直接用的工具网站）
# 目标链接必须是点开就能用的工具本身（转换器、格式化、生成器、计算器、
# 编辑器等）；文章、新闻、博客、帖子、仓库页、目录页一律不上榜。
# 标题措辞只是次要信号，一律按目标链接的域名与路径判定；直接链到工具
# 本身的上线公告可以收。

# 域名黑名单：后缀匹配（子域名同样拦截），覆盖文章/博客/新闻/社交/
# 仓库/视频/目录站与短链
BLOCKED_DOMAINS = {
    # 2027-01-02 02:37 PST / 18:37 CST 轮新到 1 条人工审补封
    # 1 子域：Connect 为面向朋友的小型社交网络服务，无工具
    # 控件信号，非浏览器即用工具
    "connect.yunedia.com",
    # 同轮再生新到 AiBi 人工审补封：带 Android 应用与注册的
    # 群聊/AI 助手服务（安装与注册信号强），非浏览器即用工具
    "reson8.life",
    # 2027-01-02 00:37 PST / 16:37 CST 轮 Ignlab 批量新到 36 条
    # 人工全审补封 4 域：BookedRadar 为 AI 电话接待服务、
    # IndiaTravelRegister 为商家名录/询价目录、DeskZX 为
    # 网站目录、Flipick 为企业视频平台落地页（演示/定价信号、
    # 无可用工具控件），均非浏览器即用工具
    "bookedradar.com",
    "indiatravelregister.com",
    "deskzx.com",
    "flipick.com",
    # 2027-01-02 00:07 PST / 16:07 CST 轮再生新到 2 条人工审
    # 补封 1 域：Rookzo 为给 Claude/ChatGPT 用的 SEO 与广告
    # 插件服务，非浏览器即用工具；My Gilla 头像编辑器保留
    "rookzo.com",
    # 2027-01-02 00:07 PST / 16:07 CST 轮 Ignlab 批量新到 36 条
    # 人工全审补封 14 域：Tapwing 为餐厅 NFC/QR 忠诚度软件服务、
    # CupomDescontos 为优惠券内容站、SecureBit 为聊天服务、
    # CNA Exam 为考试练习/指南内容站、RigCare 为车队维护 SaaS、
    # ArgenFields 为农田地图报告数据平台、Continuity 与
    # MoveReady 为无浏览器控件的服务演示落地页、Looksmax 为
    # 人脸打分娱乐测评、Rafter & Bell 为电话筛选服务、
    # Testward 为须接入 GitHub 的测试影响分析、RTAP 为
    # Windows 离线转录应用售卖页、SaaSCompass 为软件选型目录、
    # Sayda 为 AI 接待服务，均非浏览器即用工具
    "tapwing.ca",
    "cupomdescontos.com",
    "securebit.chat",
    "cnaexampracticetest.com",
    "rigcare.net",
    "argenfields.com",
    "continuity-memory-passport.snellingsdoug.chatgpt.site",
    "moveready-demo.gigglypuppy256.chatgpt.site",
    "looksmaxscale.com",
    "rafterandbell.com",
    "testward.app",
    "rtapsoftware.sell.app",
    "saascompass.si",
    "sayda.ai",
    # 2027-01-02 00:07 PST / 16:07 CST 轮新到 5 条人工全审
    # 补封 4 域：BuffChess 为国际象棋变体纯游戏、Fluid 为
    # 须装 CLI 经编码智能体使用的云端任务平台、Agent Doctor
    # 为须 SDK 接入的智能体监控 SaaS（仅注册/登录/文档入口）、
    # Tailr 为经 MCP 使用的求职自动填写服务（JS 空壳、无浏览器
    # 工具控件），均非浏览器即用工具；Timbrel 浏览器分轨保留。
    # 再生时新到 Floodlight 为须下载的桌面文件搜索应用，一并封
    "floodlight.pro",
    "buffchess.com",
    "fluid.sh",
    "theagentdoctor.com",
    "tailr-oxzj.onrender.com",
    # 2027-01-01 21:07 PST / 2027-01-02 13:07 CST 轮新到 1 条
    # 人工审补封 1 域：Nytimes.dog 为把新闻首页图片换成狗图
    # 的娱乐新奇站（无输入控件），非浏览器即用工具
    "nytimes.dog",
    # 2027-01-01 14:37 PST / 2027-01-02 06:37 CST 轮新到 3 条
    # 人工全审补封 1 域：Made So Far 为给应用加协作按钮的
    # 平台落地页（JS 空壳、无浏览器工具控件），非即用工具；
    # Writer Mode 写作工作台与 Mathy 数学技能树为即用工具保留
    "madesofar.com",
    # 2027-01-01 14:07 PST / 2027-01-02 06:07 CST 日报轮新到 3 条
    # 人工全审补封 3 域：Pivot Bench 为给 AI agent 的谜题游戏
    # 基准页（game/play/download 信号、无输入控件，纯游戏口径）、
    # Margin 为 Telegram 助手服务落地页（无浏览器工具控件）、
    # readforever 为随笔内容阅读站，均非浏览器即用工具
    "pivotthegame.com",
    "hellomargin.app",
    "readforever.sdan.io",
    # 2027-01-01 10:07 PST / 2027-01-02 02:07 CST 轮新到 7 条人工全审
    # 补封 4 域：WikiArcade 与 WikiRunnr 为维基条目竞速纯游戏、
    # theliveos 为超短落地页转化实验营销页、Recuity 为按网址
    # 采集职位数据的 API 平台，均非浏览器即用工具
    "wikiarcade.app",
    "wikirunnr.com",
    "theliveos.com",
    "recuity.ai",
    # 2027-01-01 05:07 PST / 21:07 CST 轮新到 36 条人工全审
    # 补封 8 域：LeadHoot 为 Reddit 线索邮件提醒服务、AvidTrak
    # 为通话追踪 SaaS、FeedbackChat 为 AI 聊天挂件服务、
    # Dialogoo 为视频聊天室服务、KedrConnect 为经 Telegram
    # 管理的 VPN 服务、Je Gère Mes Apparts 为房东租赁管理
    # SaaS/自托管、Dear Fortuna 为占卜/塔罗娱乐页、TennisEdge
    # 为网球统计/排名内容站，均非浏览器即用工具
    "leadhoot.com",
    "avidtrak.com",
    "feedbackchat.com",
    "dialogoo.com",
    "kedrconnect.top",
    "jegeremesapparts.fr",
    "dearfortuna.com",
    "tennisedge.ru",
    # 2027-01-01 02:37 PST / 18:37 CST 轮新到 2 条人工全审
    # 补封 1 域：F1 News 为 F1 新闻聚合站（标题自述 News、
    # archive/filter 信号），非浏览器即用工具
    "f1news.fyi",
    # 2027-01-01 00:07 PST / 16:07 CST 轮新到 11 条人工全审
    # 补封 4 域：Omi TeamUp 为 AI 队友 SaaS 落地页（无输入
    # 控件、登录/注册信号）、Skope 为设计灵感目录/画廊、
    # DevRevenue 为面向扩展的支付服务平台、Spotyum 为
    # 美食下单/烹饪服务页（JS 空壳、无工具控件），均非
    # 浏览器即用工具
    "teamup.builditomi.com",
    "skope.fyi",
    "devrevenue.net",
    "spotyum.vercel.app",
    # 2026-12-31 23:07 PST / 2027-01-01 15:07 CST 轮新到 3 条
    # 人工全审补封 2 域：metro-sim 为驾驶地铁列车的纯模拟
    # 游戏（play/simulator/score 信号），AgentHire 为按次
    # 付费购买 AI 技能的纯 API 平台，均非浏览器即用工具
    "metro-sim.unmesh.dev",
    "agenthire.cc",
    # 2026-12-31 14:37 PST / 2027-01-01 06:37 CST 轮新到 3 条
    # 人工全审补封 1 域：getreservr 为面向预约型商家的预订
    # SaaS 落地页（JS 空壳、无输入/按钮/表单控件信号），
    # 非浏览器即用工具
    "getreservr.app",
    # 2026-12-31 07:07 PST / 23:07 CST 轮新到 2 条人工全审
    # 补封 1 域：HackathonBuddy 为黑客松目录/追踪服务站
    # （分类列表、plans、signin 信号、无输入控件），非浏览器
    # 即用工具
    "hackathonbuddy.com",
    # 2026-12-31 03:37 PST / 19:37 CST 轮新到 5 条人工全审
    # 补封 1 域：SnakeKick 为贪吃蛇加足球纯游戏，按游戏口径拦
    "snakekick.com",
    # 2026-12-31 00:37 PST / 16:37 CST 轮新到 2 条人工全审
    # 补封 1 域：Gap Boom 为浏览器打砖块纯游戏，按游戏口径拦
    "gapboom.com",
    # 2026-12-30 22:37 PST / 12-31 14:37 CST 轮新到 37 条人工全审
    # 补封 6 域：SoloFlow 为 Notion 模板售卖页、LoverPoly 与
    # CatToy 与 Me Hungry 为纯游戏、Kas D'atay 为创作者打赏
    # 会员平台、Minellion 为 Minecraft 问答测验，均非浏览器
    # 即用工具；Speka 为 Windows 桌面听写应用，精确链接封禁
    "thesoloflow.com",
    "loverpoly.com",
    "playcattoy.com",
    "kasdatay.com",
    "minellion.pro",
    "mehungry.com",
    # 2026-12-30 22:07 PST / 12-31 14:07 CST 轮新到 1 条人工审
    # 补封 1 域：Tellawynn 为 3D 星球观赏/探索页（canvas、
    # explore/walk/map 信号、无输入控件），非浏览器即用工具
    "tellawynn.com",
    # 2026-12-31 22:07 PST / 2027-01-01 14:07 CST 轮新到 1 条人工审
    # 补封 1 域：Alaya.town 为开放世界探索页（canvas、walk/world
    # 信号、无输入控件），非浏览器即用工具
    "alaya.town",
    # 2027-01-01 02:07 PST / 18:07 CST 轮新到 1 条人工审补封 1 域：
    # Fredrin 为桌面应用（macOS/Windows/Linux 客户端、下载与定价
    # 信号），非浏览器即用工具
    "fredrin.com",
    # 2026-12-30 21:07 PST / 12-31 13:07 CST 轮新到 2 条人工全审
    # 补封 1 域：Realdetector 为面向 AI 智能体的 MCP 服务落地页
    # （mcp/定价信号、无输入控件），非浏览器即用工具
    "realdetector.ai",
    # 2026-12-30 14:37 PST / 12-31 06:37 CST 轮新到 5 条人工全审
    # 补封 2 域：FlickToy 为 AI 小游戏刷取信息流（纯游戏）、
    # Pipelai 为智能体 CI/CD 服务落地页（install/SDK/docker/
    # 自托管与定价信号、无输入控件），均非浏览器即用工具
    "flicktoy.com",
    "pipelai.dev",
    # 2026-12-30 06:07 PST / 22:07 CST 轮新到 9 条人工全审补封 3 域：
    # sayaimen 为给 AI 智能体安装虚构宗教的新奇页（install 信号
    # 占主导）、hq3 为新闻流/聊天平台、thegistofit 为 ArXiv 每日
    # 简报内容站，均非浏览器即用工具
    "sayaimen.com",
    "hq3.cc.cd",
    "thegistofit.app",
    # 2026-12-30 02:37 PST / 18:37 CST 轮新到 1 条人工审补封：
    # FlirtyBots 为 AI 陪伴应用的独立评测/对比站（目录/评测
    # 内容），非浏览器即用工具
    "flirtybots.com",
    # 2026-12-30 00:07 PST / 16:07 CST 轮新到 4 条人工全审补封 1 域：
    # aware.website 的 Remote 页是本地编码智能体会话的远程查看/
    # 分享页（页面仅 share 信号、无输入控件），离开本地会话无法
    # 独立使用，非浏览器即用工具
    "aware.website",
    # 2026-12-29 23:07 PST / 12-30 15:07 CST 轮新到 15 条人工全审补封 3 域：
    # DleCharts 为每日浏览器益智游戏榜单/索引目录（game/play
    # 信号占主导），MIRSAD 为需订阅的进口业务管理 SaaS 落地页
    # （dashboard/定价/订阅/演示信号占主导、无输入控件），Gliff
    # 为市场平台落地页（定价信号占主导、无输入控件），均非
    # 浏览器即用工具
    "dlecharts.com",
    "mirsadapp.com",
    "gliff.si",
    # 2026-12-29 22:07 PST / 12-30 14:07 CST 轮新到 1 条人工审补封 1 域：
    # ChaiShip 为产品发布目录/周排行榜推广平台（submit/launch/
    # directory/featured 信号占主导），属目录推广类，非浏览器即用工具
    "chaiship.com",
    # 2026-12-29 18:37 PST / 12-30 10:37 CST 轮新到 1 条人工审补封 1 域：
    # APIWallet 为预付钱包式 API/MCP 网关平台（api_key/定价/
    # 订阅信号占主导），属纯 API 平台，非浏览器即用工具
    "apiwallet.dev",
    # 2026-12-29 16:07 PST 轮新到 3 条人工全审补封 1 域：
    # New Driver Hub 为英国驾考理论测验/模拟考试备考平台
    # （quiz/定价/订阅信号占主导），属测验备考类，非工具
    "newdriverhub.co.uk",
    # 2026-12-29 20:07 CST 轮新到 4 条人工全审补封 2 域：
    # Swfactory 为 AI 编程智能体论文/发布/帖子新闻聚合站，
    # decks.arcana.land 为塔罗牌组浏览/下载目录（无搜索或
    # 输入类工具功能、下载信号占主导），均非浏览器即用工具
    "swfactory.org",
    "decks.arcana.land",
    # 2026-12-29 14:37 CST 轮新到 31 条人工全审补封 6 域：
    # Grab The Goose 为 3D 物理分拣纯游戏、Ragdoll Prison
    # 为游戏徽章清单/攻略站，均按游戏口径拦；Shiba 为 AI
    # 员工智能体平台落地页（文档/自托管信号）、GetIndexed
    # 与 Equipment Rental Software、MyFieldHub 为需注册的
    # SaaS 服务落地页（首页无可用输入、定价/注册信号占
    # 主导），均无浏览器即开即用工具功能
    "grabthegoose.com",
    "ragdollprison.com",
    "tryshiba.dev",
    "getindexed.app",
    "equipmentrentalsoftware.io",
    "myfieldhub.com",
    # 同轮二次生成释放积压 11 条人工全审再补封 4 域：
    # Skydive Alternative 为替代品目录站、Dirtillion Wiki
    # 为游戏物品数值/攻略 Wiki、Arbi-X 为足球赔率数据服务
    # 落地页（无交互元素）、Billiie 为多分支管理 SaaS 平台
    # 落地页（定价信号占主导），均非浏览器即用工具
    "skydivealternative.online",
    "dirtillionwiki.com",
    "arbi-x.com",
    "billiie.co",
    # 2026-12-29 11:37 CST 轮新到 5 条人工全审补封 3 域：
    # Wordle2 为无限 Wordle 猜词纯游戏（按游戏口径整域拦）、
    # Chorus Review 为需安装接入代码托管的智能体开发环境
    # 落地页（安装/定价信号）、StartupClosure 为创业关停
    # 清单/模板文档下载页（无输入交互、下载信号），
    # 均无浏览器即开即用工具功能
    "wordle2.org",
    "buildwithchorus.com",
    "startupclosure.com",
    # 2026-12-29 21:07 CST 轮新到 3 条人工全审补封 1 域：
    # Homemade 为每分支一台云电脑的开发环境 SaaS 落地页
    # （定价/文档信号占主导），非浏览器即开即用工具
    "homemade.dev",
    # 2026-12-29 11:07 CST 轮新到 3 条人工全审补封 1 域：
    # Cowork.fm 为陌生人共听的社交电台娱乐站（每日一间房
    # 听歌聊天），无浏览器即开即用工具功能
    "cowork.fm",
    # 2026-12-29 08:07 CST 轮新到 4 条人工全审补封 3 域：
    # Setofeyes 为 AI/机器人编程竞赛（排行榜/计分信号）、
    # Scamlings 为反诈骗主题纯游戏、Megs 为浏览器街头足球
    # 纯游戏，均非浏览器即用工具，按游戏口径整域拦
    "setofeyes.io",
    "scamlings.com",
    "megs.gg",
    # 2026-12-29 02:37 CST 轮新到 3 条人工全审补封 1 域：
    # 7MEX 为面向 AI 智能体的交易系统平台（首页无输入/表单
    # 交互、文档信号），无浏览器即开即用工具功能
    "7mex.ai",
    # 2026-12-29 01:07 CST 轮积压释放 10 条人工全审补封 3 域：
    # Unfographic 为 Chrome 扩展落地页（仅预置示例演示、
    # 处理自己的图表需装扩展），Referencer 为产品拆解内容库（浏览型、无工具
    # 功能），Webnerd 为 RSS 内容阅读平台（精选订阅包/社区
    # 内容），均无浏览器即开即用工具功能
    "unfographic.com",
    "referencer.io",
    "webnerd.ai",
    # 2026-12-28 23:37 CST 轮新到 6 条人工全审补封 2 域：
    # LanzAudio 为 AI 朗读故事内容库（收听内容、非工具），
    # ClaimFeed 为医保理赔数据 API/服务落地页（首页无交互
    # 输入、文档与定价信号），均无浏览器即开即用工具功能
    "lanzaudio.app",
    "claimfeed.app",
    # 2026-12-28 22:37 CST 轮新到 8 条人工全审补封 1 域：Talkasu
    # 为对话练习应用落地页（无输入/文本框、应用商店信号），
    # 无免登录即开即用浏览器工具功能
    "talkasu.com",
    # 2026-12-28 21:37 CST 轮新到 7 条人工全审补封 3 域：
    # Newsroom Floor 为媒体品牌服务落地页（定价/订阅信号）、
    # Agapp 为需下载的 Godot 智能体应用（下载信号、无可用
    # 输入）、MachSTT 为纯语音转文字 API 平台，均无浏览器
    # 即开即用工具功能
    "newsroomfloor.com",
    "agapp.dev",
    "machstt.com",
    # 2026-12-28 19:37 CST 轮新到 1 条人工审补封 1 域：Refgrow
    # 为联盟/推荐计划 SaaS 平台（需把跟踪脚本/组件装进
    # 自家应用、定价信号占主导），无免登录即开即用工具
    "refgrow.com",
    # 2026-12-28 18:37 CST 轮新到 1 条人工审补封 1 域：TYMORA
    # 为 AI 助手营销落地页（无输入/按钮/表单等交互元素），
    # 无浏览器即开即用工具功能
    "tymora.ai",
    # 2026-12-28 16:07 CST 轮新到 pass 4 条人工审补封 2 域：
    # Conjuro 为客户计费 SaaS 落地页（注册/定价信号、无免登录
    # 可用工具）、Gordon 为智能体商务平台模型展示页（无可用
    # 输入），均无浏览器即开即用工具功能
    "conjuro.app",
    "withgordon.ai",
    # 2026-12-28 14:37 CST 轮二次生成释放补封 1 域：Agentscm
    # 为 CI/CD 智能体平台（安装/定价信号），非浏览器即用工具
    "agentscm.ai",
    # 2026-12-28 14:37 CST 轮新到 36 条人工全审补封 5 域：
    # Free Proxy List 为代理列表/目录、Physio Companion 与
    # WorkspaceB2B 为服务/SaaS 落地页（无可用输入、定价信号）、
    # 答案针AI 为 GEO 营销服务页、Spirit Light Oracles 为
    # 塔罗/星座娱乐内容，均无浏览器即开即用工具功能
    "thefreeproxylist.com",
    "physio-companion.com",
    "workspaceb2b.com",
    "answai.cn",
    "spiritlightoracles.com",
    # 2026-12-27 23:37 CST 轮新到 pass 5 条人工审补封 2 域：
    # Hourglass 为漫游历史时代的体验页、hackersx 为 HN 内容
    # 阅读器，均无点开能直接用的工具功能，按体验/内容口径拦
    "enterhourglass.com",
    "hackersx.com",
    # 2026-12-27 20:37 CST 轮新到 pass 2 条人工审补封 1 子域：
    # Macbeth as Puppet Theater 为木偶剧场娱乐/内容页
    # （play/audio 信号），无浏览器即开即用工具功能；
    # 只封该子域，不封父域
    "macbeth.10kilobyte.com",
    # 2026-12-27 20:07 CST 轮新到 36 条人工全审补封 6 域：
    # Abaddon Weapons 为 Roblox 游戏武器数据对比（游戏攻略库）、
    # Indian Web Developers 为开发者社区展示站、Attractiveness
    # Test 为颜值测评、EssayMateAI 与 TentBrief 无浏览器可用
    # 界面（应用/Excel 模板落地页）、Kapsul Waktu 为时间胶囊
    # 娱乐页，均非点开就能用的工具网站
    "abaddontrello.org",
    "indianwebdevelopers.com",
    "attractiveness-test.io",
    "essaymateapp.com",
    "tentbrief.com",
    "kapsulwakt.com",
    # 同轮二次生成释放 3 条再补封 2 域：Diveoff Game 为纯
    # 游戏、ReadSignFlow 无浏览器可用界面（签批落地页）
    "diveoffgame.com",
    "readsignflow.com",
    # 2026-12-27 16:07 CST 轮新到 pass 7 条人工全审补封 3 域：
    # sloppy.news 为 HN 文章镜像加投票（新闻内容）、Tower of HN
    # 为漫游听评论的体验页、whatthefuck.in 为每日图表内容站，
    # 均无点开能直接用的工具功能
    "sloppy.news",
    "towerofhn.taptappers.club",
    "whatthefuck.in",
    # 2026-12-27 14:07 CST 轮 Ignlab 批量积压释放 39 条人工全审补封 6 域：
    # Throw Hands 为石头剪刀布纯游戏、Ohmydle 为每日 Wordle 类猜词游戏、
    # Idleton 为 3D 虚拟小屋装饰/日记（游戏化空间）、AI Lessons Ranked
    # 为 AI 课程排名目录、DyrDyr.dk 为宠物用品比价集市、Nora AI Chat
    # 为聊天机器人指南页，均无点开能直接用的工具功能
    "dailycupping.com",
    "throwhands.xyz",
    "ohmydle.com",
    "idleton.com",
    "ailessonsranked.com",
    "dyrdyr.dk",
    "noraai.chat",
    # 2026-12-27 10:37 CST 轮新到 pass 2 条人工审补封 1 域：
    # Unshut 为需安装到手机并预下载约 270MB 离线库的
    # 可安装 Web 应用（install 信号占主导、无浏览器
    # 即开即用工具界面），非点开就能用的工具网站
    "unshut.org",
    # 2026-12-27 17:07 CST 轮新到 pass 1 条人工审补封 1 域：
    # yPrompt 为 iPhone/iPad 提词器应用落地页（iphone/ipad/
    # app_store/download 信号占主导，无 web app/登录入口），
    # 非点开就能用的工具网站
    "yprompt.app",
    # 2026-12-27 18:07 CST 轮新到 pass 2 条人工审补封 1 域：
    # WorknProof 为初创公司目录浏览/筛选站（search/filter/
    # browse 信号占主导），是目录页而非点开能直接用的工具
    "worknproof.online",
    # 2026-12-27 08:37 CST 轮新到 pass 1 条人工审补封 1 域：
    # StartScreen 为分享 vibe coded 游戏的游戏分享/目录
    # 平台，纯游戏内容，非浏览器即开即用工具
    "startscreen.gg",
    # 2026-12-26 19:37 CST 轮新到 pass 3 条人工审补封 2 域：
    # MAN UP 为纯躲避游戏（标题自述 dodge game）；Gigbot
    # 为 AI 智能体经 MCP 发任务/竞标的任务市场平台，
    # 无浏览器即开即用工具界面，均非工具
    "manup20.men",
    "gigbot.work",
    # 2026-12-26 17:07 CST 轮新到 pass 1 条人工审补封 1 域：
    # OpenCognition 为共享 token/算力解开放问题的智能体
    # 问题看板平台（agent/problem 信号占主导，无输入/表单/
    # 提交等浏览器即开即用工具界面），非工具
    "opencognition.dev",
    # 2026-12-26 07:37 CST 轮新到 pass 2 条人工审补封 2 域：
    # Xrpc.sh 为多链 RPC/MCP 纯 API 平台（endpoint/api key/
    # 按调用付费信号占主导）；RickshawBench 为 AI 3D 模型
    # 基准排行榜/画廊展示站（leaderboard/gallery 信号，
    # 无输入/画布/表单工具界面），均非浏览器即开即用工具
    "xrpc.sh",
    "rickshawbench.com",
    # 2026-12-26 05:07 CST 轮新到 pass 人工审补封 1 域：
    # AI Self Portraits in SVG 为各模型自画像图片展示集，
    # 无生成/上传等浏览器即开即用工具功能，非工具
    "aiselfsvgs.com",
    # 2026-12-26 00:37 CST 轮热点抽查补封 1 域：
    # Hacklab 为副业项目展示/发现目录站（Pinterest for
    # Sideprojects），无浏览器即开即用工具功能信号
    "hacklab.so",
    # 同轮新到 pass 人工审补封 1 域：Rust Legacy 复刻为纯游戏
    "rustinrust.com",
    # 2026-12-25 16:07 CST 轮新到 7 条 pass 人工审补封 2 域：
    # Key Weave 为需下载安装的 VST3/AU 钢琴伴奏插件，
    # Aryansaxena.fyi 为个人交互作品集，均非浏览器即开即用工具
    "hannes-software.com",
    "aryansaxena.fyi",
    # 2026-12-25 14:37 CST 轮 Ignlab 批量新到 33 条人工审补封 5 域：
    # That Wasn't Aired 为真人秀 bingo/选秀联赛纯游戏，
    # creem.io 为技能包售卖产品页，NearbyBooker 为 AI 预约
    # 代运营服务营销页，HUNGER Companion 为游戏陪玩地图/
    # 任务追踪攻略站，Vitamin.tools 为广告充值返现服务，
    # 均非浏览器即开即用工具
    "thatwasntaired.com",
    "creem.io",
    "nearbybooker.com",
    "hungerkit.com",
    "vitamin.tools",
    # 2026-12-25 04:07 CST 轮新到 4 条人工审补封 2 域：
    # 2026 in Headlines 为年份头条回顾游戏/体验站（游戏/
    # 得分/挑战信号），Why AI Is Bad 为反 AI 观点分享社区，
    # 均非浏览器即开即用工具
    "2026inheadlines.online",
    "whyaiisbad.com",
    # 2026-12-25 02:07 CST 轮新到 3 条人工审补封 1 域：
    # Booknomics 为印地语/英语图书摘要内容站，只有浏览/
    # 搜索内容信号，无浏览器即开即用工具界面
    "booknomics.com",
    # 2026-12-24 22:37 CST 轮新到 4 条人工审补封 1 域：
    # Keystroke sound-lab 为 Mac 桌面应用的营销页（Get for
    # Mac、macOS 付费应用），无浏览器即开即用工具界面
    "onekeystroke.com",
    # 2026-12-24 21:37 CST 轮新到 9 条人工审补封 2 域：
    # airlinesfun 为纯飞行游戏，OpenNöe 为 MCP 记忆层
    # API/SaaS 落地页，均无浏览器即开即用工具界面
    "airlinesfun.com",
    "opennoe.com",
    # 2026-12-24 20:37 CST 轮新到 2 条人工审补封 1 域：
    # Paravion 为按封付费的邮件营销 SaaS 营销落地页，
    # 无浏览器即开即用工具界面（定价/订阅信号）
    "sendparavion.com",
    # 2026-12-24 16:37 CST 轮积压放行 27 条人工审补封 6 域：
    # EVPointHub 为充电桩目录，Gothic Lockpick 为游戏解谜
    # 攻略，Lifepathnumber 为命理测算，DM Flow、FormPip、
    # Creator Roam 均为无可用工具界面的 SaaS 营销落地页
    "evpointhub.com",
    "gothiclockpicking.com",
    "lifepathnumber.org",
    "dmflow.app",
    "formpip.com",
    "creatorroam.com",
    # 2026-12-24 16:37 CST 轮新到 17 条人工审补封 2 域：
    # RAGE MATE 为 Windows 游戏伴侣桌面应用，MegaChef 为
    # AI 项目展示/目录站，均非浏览器即开即用工具
    "ragemateofficial.workers.dev",
    "ragemate.com",
    "megachef.ai",
    # 2026-12-24 16:07 CST 轮新放行 8 条人工审补封 4 域：
    # git.gp 为提交竞速纯游戏，OpenSurgery 为需账号的手术
    # 模拟器，Virtual Fireworks 为烟花娱乐模拟，21st 为
    # React 组件目录/库，均非浏览器即开即用工具
    "git.gp",
    "opensurgery.com",
    "virtualfireworks.org",
    "21st.dev",
    # 2026-12-24 00:37 CST 轮新到 8 条人工审补封 2 域：
    # Community Cloud 为需自建节点的 Kubernetes 自托管云
    # 平台（安装/下载信号），Bureau 为需集成进自有 C++
    # 工程的游戏 UI 库文档/演示页，均非浏览器即开即用工具
    "community-cloud.technology",
    "bureau.tubatuba.net",
    # 2026-12-24 00:07 CST 轮新到 7 条人工审补封 2 域：
    # Omacloud 为需装客户端的加密备份同步服务（安装/下载
    # 信号），Wildcatter Black Gold 为钻井计分纯游戏
    # （分数/排行榜信号），均非浏览器即开即用工具
    "omacloud.computer",
    "wildcatter-black-gold.pages.dev",
    # 2026-12-23 17:37 CST 轮新到 2 条人工审补封 2 域：
    # PortOS 为智能家居 API/MCP 平台（需连接设备与外部
    # AI 客户端，无浏览器即开即用工具界面），Rarewords
    # 为每日生词纯游戏，均非浏览器即开即用工具
    "portoperatingsystem.com",
    "pzlgames.com",
    # 2026-12-23 16:37 CST 轮新到 22 条人工审补封 2 域
    # （简介+信号实测）：WikiDrive 为团队消息服务预发布
    # 落地页（下载信号、无输入/按钮交互），AIVI Campus
    # OS 为 AI 模拟面试服务落地页（无输入/按钮、仅应用
    # 入口链接），均无浏览器即开即用工具界面
    "wikidrive.app",
    "aivicampus.com",
    # 同轮二次生成释放积压 21 条人工审补封 1 域：2026
    # Self-Employed Tax Command Center 为付费 Excel
    # 工作簿下载商品（下载信号），非浏览器即开即用工具
    "tax-command-center-2026.deed.page",
    # 2026-12-23 16:07 CST 轮积压释放 5 条人工审补封 3 域
    # （标题/简介+信号实测）：Axiom MCP 为可观测平台的
    # MCP/API 集成页，YoLearn 为真人/AI 辅导服务落地页
    # （注册/定价信号），TraceX 为需接入数据库与日志的
    # AI 工程师服务（安装/MCP 信号），均无浏览器即开
    # 即用工具界面，非浏览器即开即用工具
    "axiom.co",
    "yolearn.ai",
    "tracexpro.com",
    # 2026-12-23 15:37 CST 轮新到 28 条人工审补封 7 域
    # （简介+信号实测）：Zangeki Tofu 为纯 3D 浏览器动作
    # 游戏，Thiqa 为承包商目录/清单平台，TranscriptFetch
    # 为纯转录 API 平台，Yirla、Pairloom、ActaPack、
    # Jolted 均为定价/服务型落地页、无浏览器即开即用工具
    # 界面，均非浏览器即开即用工具
    "zangekitofu.net",
    "thiqabatin.com",
    "transcriptfetch.com",
    "yirla.com",
    "pairloomai.com",
    "actapack.com",
    "jolted.io",
    # 2026-12-23 05:07 CST 轮新到 3 条人工审补封 2 域：
    # SkillRabbit 为接入外部 AI 客户端的连接器教练服务，
    # 网站本身只是落地页；Daily Fix 为每日谜题纯游戏合集，
    # 均非浏览器即开即用工具
    "skillrabbit.ai",
    "dailyfix.lol",
    # 2026-12-22 15:37 CST 轮新到 30 条人工审补封 4 域
    # （简介+信号实测）：Road Mates 为教练社区、The
    # Chivalry Test 为纯问答测验、MentionBird 为 AI 可见度
    # SaaS 服务落地页（定价信号为主、无可用工具界面）、
    # SpicaCMS 为 CMS 运行时平台，均非浏览器即开即用工具
    "roadmates.co",
    "thechivalrytest.online",
    "mentionbird.ai",
    "spicacms.com",
    # 同轮第二次生成释放 7 条补封 2 域：Shot Planner 为
    # 付费离线 HTML 模板商品页、Sheela by QurHealth 为
    # 企业医疗语音 AI 服务落地页，均非即开即用工具
    "nie-studio-tools-shop.fourthwall.com",
    "qurhealth.com",
    # 2026-12-22 09:07 CST 轮新到 4 条人工审补封 2 域：
    # Resumaine、Productaine 均为须装到自有服务器的授权
    # 自托管软件，非浏览器即开即用工具
    "resumaine.com",
    "productaine.com",
    # 2026-12-22 08:07 CST 轮第二批释放 16 条人工审补封 9 域
    # （简介信号）：Risklytics、Loopthink 为 MCP 服务/网关，
    # TwexAPI 为纯 REST API，Kaiva Cloud 为后端 API 平台，
    # madOps 为可自托管 CRM 平台，AIsubOne 为 AI 订阅转售
    # 服务，HypeProxies 为代理 IP 售卖，Renderit、Lionrapid
    # 为需接入的边缘代理服务，均非浏览器即开即用工具
    "risklytics.com",
    "madops.ai",
    "aisubone.com",
    "kaiv.ai",
    "hypeproxies.com",
    "loopthink.ai",
    "renderit.now",
    "lionrapid.com",
    "twexapi.io",
    # 同轮第三批释放 2 条补封 1 域：Architect Inference 为
    # LLM 推理算力竞价交易平台，非浏览器即开即用工具
    "architect.co",
    # 2026-12-22 08:07 CST 轮新到 15 条人工审补封 7 域（信号
    # 实测）：AgentAPIGate、ZENITH Code、Xora 为纯 API/MCP
    # 平台，Low Code No Code 为工具目录站，PrivateByte 为
    # VPS 托管服务，Hronika 为代理检查点接入服务（无输入
    # 界面、文档/GitHub 信号为主），Deadair 为定时任务监控
    # 接入服务（无输入/按钮界面），均非浏览器即开即用工具
    "agentapigate.ai",
    "zenithcode.net",
    "lowcodenocode.org",
    "privatebyte.com",
    "xora.sh",
    "hronika.io",
    "deadair.dev",
    # 2026-12-22 03:07 CST 轮新到 5 条人工审补封 1 域（信号
    # 实测）：Market Microstructure Toy Problem 链到 Box 文件
    # 共享下载页（download/install 信号、无工具界面），非浏览
    # 器即开即用工具；全库 app.box.com 仅命中本条
    "app.box.com",
    # 2026-12-21 21:37 CST 轮新到 4 条人工审补封 4 域（信号
    # 实测）：Artificial Deficiency 为 AI 讽刺新闻站、ScaleCraft
    # 为系统设计面试备考内容站、DeployWatchers 为录制演示页
    # （真工具须接入自家部署）、I Am Alive 为短篇小说内容站，
    # 均非浏览器即开即用工具；全库各仅命中本条
    "artificialdeficiency.com",
    "scalecraft.opendev.co.in",
    "hn.deploywatchers.com",
    "i-am-alive.pages.dev",
    # 2026-12-21 15:37 CST 轮积压释放新到 35 条人工审补封 7 域
    # （信号实测）：照片滑动画廊、餐厅扫码点餐服务、编码代理
    # 建站平台、生日关系配对测评、催款落地页（无交互信号）、
    # 迁移工具包售卖页、购房清单内容页，均非浏览器即开即用
    # 工具；全库各仅命中本条
    "shutterographer.com",
    "solartrade.co.kr",
    "spronta.com",
    "checkmytype.com",
    "tahsilpay.pages.dev",
    "migratepack.com",
    "propbrief.nz",
    # 2026-12-21 15:07 CST 轮积压释放新到 33 条人工审补封 9 域
    # （信号实测）：桌面应用下载站、每日诊断猜测纯游戏、脚手架
    # 交易市场、户外活动票务目录、诊所订阅系统落地页、位置
    # 情报软件宣传页、体型问卷测评、巴黎餐厅酒吧目录、AI
    # 角色聊天娱乐站，均非浏览器即开即用工具；全库各仅命中本条
    "pythongreatagain.com",
    "dsmdle.net",
    "scaffoldexchange.com",
    "add-venture.co",
    "pulseclin.com.br",
    "wanderland.earth",
    "kibbereport.com",
    "privaspot.com",
    "memia.chat",
    # 2026-12-21 14:07 CST 轮新到 3 条人工审补封 3 域（信号实测）：
    # Cozy Rock 为每日打卡挑战分享/主持门户、NanoSimulations 为
    # 分子制造提案宣传页、Kotha 为匿名随机聊天服务，均非浏览器
    # 即开即用工具；全库各仅命中本条
    "cozyrocks.com",
    "nanosimulations.com",
    "kotha.dpdns.org",
    # 2026-12-21 12:37 CST 轮新到 1 条人工审补封 1 域：
    # Reside 23 为可变衣柜的实体托运行李箱产品落地页，
    # 非浏览器即开即用工具；全库仅命中本条
    "usefulls.com",
    # 2026-12-21 09:07 CST 轮新到 9 条人工审补封 3 域（信号实测）：
    # AI Services Index 为 AI 服务目录比价索引、Qiklaunch 为
    # 产品发布目录、Bizmanualz 为 Word 格式 SOP 模板售卖，
    # 均非浏览器即开即用工具；全库各仅命中本条
    "aiservicesindex.com",
    "qiklaunch.com",
    "bizmanualz.com",
    # 2026-12-21 06:07 CST 轮新到 2 条人工审补封 2 域（实测确认）：
    # AI Understanding /agents 为一键命令安装的 AI 代理技能页、
    # HN Readings 为 Hacker News 提及书籍的内容目录，均非
    # 浏览器即开即用工具；全库各仅命中本条
    "aiunderstanding.org",
    "hn-readings.pages.dev",
    # 2026-12-21 03:07 CST 轮新到 2 条人工审补封 1 域（实测确认）：
    # Piano Jazz 为广播节目集归档检索收听站，属内容目录，
    # 非浏览器即开即用工具；全库仅命中本条
    "pianojazz.nyc",
    # 2026-12-21 01:07 CST 轮新到 3 条人工审补封 1 域（实测确认）：
    # Be Right Back 为本地优先的 macOS 桌面应用下载落地页，
    # 非浏览器即开即用工具；全库仅命中本条
    "berightback.xyz",
    # 2026-12-20 23:37 CST 轮新到 2 条人工审补封 1 域：Spellion
    # 为找稀有词写书的纯游戏，非浏览器即开即用工具；标题门同步
    # 加 "cozy game" 与 "debugging game" 规则，全库各仅命中本条
    "spellion.org",
    # 2026-12-20 16:07 CST 轮四轮生成新到 2 条人工审补封 1 域：
    # AIMiracle 为面向 AI 代理的 MCP 愿望墙与点对点支付服务，
    # 非浏览器即开即用工具；全库仅命中本条
    "aimiracle.lushha21.workers.dev",
    # 2026-12-20 16:07 CST 轮三轮生成积压释放 31 条人工审补封
    # 7 域：Excel 模板下载售卖、薪资指南内容站、Lovable 产品
    # 线索目录、泰国营地活动目录、爱达荷商家目录、每日拼图
    # 纯游戏、浏览器建城纯游戏，均非浏览器即开即用工具
    "excelworkstable.com",
    "salarysouq.com",
    "vibecodedindex.com",
    "dekport.com",
    "idahocards.com",
    "mergesaw.com",
    "smallopolis.com",
    # 2026-12-20 16:07 CST 轮二轮生成新到 6 条人工审补封 1 域：
    # Tarry 需在自有 PC 上本地运行 AI 助手，属自托管/本地安装，
    # 非浏览器即开即用工具；全库仅命中本条
    "tarry.here",
    # 2026-12-20 16:07 CST 轮新到 5 条人工审补封 1 域：Hue 为面向
    # AI 代理的模拟环境 API/MCP/SDK 平台，无自助注册、需预约演示，
    # 非浏览器即开即用工具；全库仅命中本条
    "hue.run",
    # 2026-12-20 15:07 CST 轮新到 3 条人工审补封 1 域（浏览器实测
    # 确认）：Perch 为 iPhone/Mac 阅读应用的下载落地页，网页只有
    # 样本文本演示、不能粘贴或上传自有内容朗读，非浏览器即开
    # 即用工具；全库仅命中本条
    "perchreader.com",
    # 2026-12-20 11:37 CST 轮新到 3 条人工审补封 1 域（实测确认）：
    # Color Matching Game 为凭眼力调色的纯游戏，非浏览器即开
    # 即用工具；全库仅命中本条
    "colormatchinggame.app",
    # 2026-12-20 08:37 CST 轮新到 2 条人工审补封 1 域（实测确认）：
    # Tyne 为面向 AI 代理的供应商目录与线索服务页，非浏览器
    # 即开即用工具；全库仅命中本条
    "tyne.one",
    # 2026-12-20 04:37 CST 轮新到 1 条人工审补封 1 域（实测确认）：
    # Brokersocket 为托管 MT4/MT5/cTrader 终端的纯 API 平台，
    # 非浏览器即开即用工具；全库仅命中本条
    "brokersocket.com",
    # 2026-12-20 04:07 CST 轮新到探查 pass 4 条人工审补封 2 域
    # （实测确认）：Jazz Report 为纽约爵士演出列表目录、Just
    # Lock In 为每周创业点子列表，均非浏览器即开即用工具；
    # 全库各仅命中本条
    "jazz.report",
    "justlock.in",
    # 2026-12-19 23:07 CST 轮新到探查 pass 4 条人工审补封 3 域
    # （实测确认）：Smartest Country 为纯国家问答游戏、Elephant
    # 为需本地运行客户端捐赠磁盘空间、Eyro 为机器人数据规格页，
    # 均非浏览器即开即用工具；全库各仅命中本条
    "smartestcountry.org",
    "elephant.stavros.io",
    "eyro.si",
    # 2026-12-19 22:37 CST 轮新到 2 条人工审补封 2 域（实测确认）：
    # Pageford Library 为虚拟社交图书馆漫游/阅读空间、OpenGame
    # 上的胰岛建造为纯游戏，均非浏览器即开即用工具；全库各仅
    # 命中本条
    "pagefordlibrary.com",
    "opengame.io",
    # 2026-12-19 20:07 CST 轮二次生成放行积压与新到共 10 条人工审
    # 补封 4 域（实测确认）：Yournotify 为营销触达 SaaS 售卖页、
    # SansHead 为面向 AI agent 的客服系统售卖页、Qtools 为需安装
    # 的命令行工具、Betta Fish Market 为斗鱼电商商店，均非浏览器
    # 即开即用工具；全库各仅命中本条
    "yournotify.com",
    "sanshead.com",
    "qtools.sh",
    "bettafishmarket.co.uk",
    # 2026-12-19 20:07 CST 轮新上榜 39 条人工审补封 5 域（实测确认）：
    # Everyday Card Games 为纯纸牌游戏站、iAir Home 为墨西哥房产
    # 营销管理站、UniFlow WaSaaS 为 WhatsApp Business API SaaS
    # 售卖页、School Guardian 360 为学校管理 SaaS 落地页、
    # Outaya 为线下聚会社区服务，均非浏览器即开即用工具；
    # 全库各仅命中本条
    "everydaycardgames.com",
    "iairhome.com",
    "whatsapp.unimanage.in",
    "schoolguardian360.com",
    "outaya.com",
    # 2026-12-19 19:37 CST 轮新到人工审补封 4 域（实测确认）：
    # HairTypes 为发型指南加测验、RNDSOL 为软件外包工作室、
    # Allot Lines 为音乐发行分发服务、AdSwap 为跨推广广告 SDK
    # 平台，均非浏览器即开即用工具；全库各仅命中本条
    "hairtypes.org",
    "rndsol.com",
    "allotlines.com",
    "adswap.dev",
    # 2026-12-19 16:07 CST 轮新到 6 条人工审补封 3 域（实测确认）：
    # Once UI 为 React/Next.js 设计系统组件库、ML News 为机器学习
    # 新闻聚合站、CommentOrComplaint 为恶搞投诉表单，均非浏览器
    # 即开即用工具；全库各仅命中本条
    "once-ui.com",
    "mlnews.fyi",
    "commentorcomplaint.com",
    # 2026-12-19 13:07 CST 轮新到 5 条人工审补封 1 域（实测确认）：
    # OffLearn 为需下载安装引擎的离线问答库，首页无浏览器工具界面，
    # 非浏览器即开即用工具；全库仅命中本条
    "offlearn.org",
    # 2026-12-19 05:37 CST 轮新到 3 条人工审补封 2 域（实测确认）：
    # Niblings/Bloody Nora 为 $29 硬件 puck 的产品页、Sýndarvík
    # 为 GTA 风格开放世界纯游戏，均非浏览器即开即用工具
    "bloodynora.ai",
    "syndarvik.is",
    # 2026-12-19 02:37 CST 轮二次生成新到 3 条人工审补封 1 域
    # （实测确认）：Pixel Router 为面向开发者的图像/视频模型
    # API 与 MCP 平台，非浏览器即开即用工具；全库仅命中本条
    "pixelrouter.ai",
    # 2026-12-19 02:07 CST 轮新到 4 条人工审补封 1 子域（实测确认）：
    # city.dubdigger.com 为把音乐数据库渲染成 3D 城市的交互艺术
    # 可视化页，非浏览器即开即用工具；全库仅命中本条
    "city.dubdigger.com",
    # 2026-12-19 01:07 CST 轮新到 6 条人工审补封 4 域（实测确认）：
    # Doom in Game of Life 为纯游戏、theBizness.ai 为需接入支付
    # 账号的 B2B 归因分析售卖页、Femto 为 CSS 样式库文档站、
    # Socket Index 为芯片选择研究索引/报告站，均非浏览器
    # 即开即用工具；各域全库仅命中本条
    "doom2life.pages.dev",
    "thebizness.ai",
    "femto.style",
    "socketindex.com",
    # 2026-12-19 00:07 CST 轮新到 5 条人工审补封 2 子域（实测确认）：
    # Celeste Classic 多人版为纯游戏、Glengarry 节日灯光秀为
    # 漫游体验页，均非浏览器即开即用工具；各子域全库仅命中本条
    "celeste.rugu.dev",
    "glengarry-xmas.rogerdickey.com",
    # 2026-12-18 16:07 CST 轮二次生成探查 pass 24 条人工审补封 13 域
    # （实测确认）：Heedeo/agentcall/Revternal 为面向企业或智能体的
    # API 与服务落地页，StackBlaze/KADS/Revolte 为需接入账号的
    # B2B 平台售卖页，Clipwing 为团队代制作视频的服务页，
    # Space World 96 为 3D 展会漫游、Cubicles 为办公室元宇宙游戏，
    # FeatureTape 为桌面应用，Hebbian RUA 为机器人硬件服务，
    # FindMeProfit 为 iPhone 拍摄应用，Aura 为可穿戴硬件，
    # 均非浏览器即开即用工具；各域全库仅命中本条
    "heedeo.com",
    "agentcall.dev",
    "stackblaze.com",
    "revternal.com",
    "clipwing.pro",
    "spaceworld.homerow.club",
    "kads.ai",
    "featuretape.com",
    "hebbianrobotics.com",
    "cubicles.lol",
    "aura.talk",
    "findmeprofit.com",
    "revolte.ai",
    # 2026-12-18 16:07 CST 轮探查 pass 6 条人工审补封 4 域（实测确认）：
    # Periscope 为面向企业的智能体就绪审计/演示服务落地页、
    # RightFont 为需下载的 Mac/Windows 原生字体管理器、
    # Murshid 为需下载的桌面浏览器、Drift: One Life 为在人体内
    # 探索的纯游戏，均非浏览器即开即用工具；各域全库仅命中本条
    "getperiscope.ai",
    "rightfontapp.com",
    "murshid.one",
    "body-atlas-drift.divyaansh.chatgpt.site",
    # 2026-12-18 14:07 CST 轮新到 2 条人工审补封 1 域（源站简介确认）：
    # Talebound Puzzle Solver 为 WoW 游戏谜题解法/攻略站，
    # 属游戏答案站而非通用工具；离线验全库 8695 条仅命中本条，0 误伤
    "taleboundpuzzle.world",
    # 2026-12-18 13:07 CST 轮新到 1 条人工审补封 1 域（实测确认）：
    # The Age Ahead 是长寿新闻与诊所/检测/补剂对比目录站，
    # 非浏览器即开即用工具本身；离线验全库 8701 条仅命中本条，0 误伤
    "theageahead.com",
    # 2026-12-18 12:37 CST 轮新上榜 2 条人工审补封 1 域（实测确认）：
    # BonZumo 为餐厅 POS 售卖/演示联系落地页，无登录或应用入口，
    # 访客点开没有能直接用的工具，按售卖页口径拦；离线验全库
    # 8698 条仅命中本条，0 误伤
    "bonzumo.com",
    # 2026-12-18 12:07 CST 轮新到 36 条人工审补封 5 域（源站简介确认）：
    # Yujun Cloud 为云服务器/VPS 销售落地页、Sumbreak Answer 为
    # LinkedIn 每日游戏答案/提示站、preme.dev 为观看 AI 模型打
    # Magic 牌的演示页、Hemzi 为派对游戏/聊天应用、GoPod 为播客
    # 推广服务落地页，均非浏览器即开即用工具；离线验全库
    # 8705 条各仅命中本条，0 误伤
    "yujuncloud.com",
    "sumbreakanswer.com",
    "preme.dev",
    "hemzi.app",
    "gopod.io",
    # 同轮二次生成新到 Zentrik 为 B2B 产品管理软件售卖页
    # （预约演示/免费试用入口），访客点开没有能直接用的工具，
    # 按售卖页口径拦；全库仅命中本条，0 误伤
    "zentrik.ai",
    # 2026-12-18 10:37 CST 轮新到 1 条人工审补封 1 域（源站简介确认）：
    # Onei AI 是 AI 工具/技能/MCP 服务器的精选目录站，
    # 非浏览器即开即用工具本身；离线验全库 8661 条仅命中本条，0 误伤
    "onei.ai",
    # 2026-12-18 10:07 CST 轮新到 2 条人工审补封 2 域（实测确认）：
    # VibeDrop 是展示/提交 vibe coded 应用的展示平台（目录类），
    # Duckparq 是需安装单二进制自托管的监控工具，均非浏览器
    # 即开即用工具；离线验全库 8663 条各仅命中本条，0 误伤
    "vibedrop.01a.in",
    "duckparq.com",
    # 2026-12-18 08:07 CST 轮新到人工审补封 1 域（实测确认）：
    # Alternativer 是找 AI 工具替代品的编辑精选目录站，
    # 非浏览器即开即用工具本身；离线验全库 8663 条仅命中本条，0 误伤
    "alternativer.org",
    # 2026-12-18 06:37 CST 轮新到人工审补封 1 域（实测确认）：
    # BSOLart 是平面/编辑/网页设计工作室的服务落地页，
    # 非浏览器即开即用工具；离线验全库 8653 条仅命中本条，0 误伤
    "bsolart.com",
    # 2026-12-18 00:07 CST 轮新到 6 条人工审补封 3 域（实测确认）：
    # StockGone 是代投广告的 done-for-you 服务落地页、
    # GafBrain 只有故事页与 GitHub 自建入口（自托管）、
    # partner.bz 是合伙人压力测试问卷，均非浏览器即开即用
    # 工具；离线验全库 8667 条各仅命中本条，0 误伤
    "stockgone.app",
    "gafbrain.gaf.nyc",
    "partner.bz",
    # 2026-12-17 21:37 CST 轮新到 34 条人工审补封 10 域（实测确认）：
    # Fortnite Rosie 游戏攻略、Capital Reads/Books About Film
    # 书籍目录、Ring History 赛事历史数据库、Bookstorez 电子书
    # 市场、Vetofox 纯 API 风控平台、DDANJJAK 友谊问卷、
    # Luna Alley 塔罗运势、Noctist 流星模拟观赏、StructPR 需
    # 安装的 GitHub App，均非浏览器即开即用工具；离线验全库
    # 8729 条各仅命中本条，0 误伤
    "fortniterosie.com",
    "capitalreads.com",
    "booksaboutfilm.com",
    "ringhistory.com",
    "bookstorez.io",
    "vetofox.com",
    "ddanjjack.grow-it.kr",
    "lunaalley.com",
    "noctist.com",
    "structpr.dev",
    # 2026-12-17 19:37 CST 轮审计上一轮未发布生成补封（实测确认）：
    # MakerHunt 一批公司官网混入——hizlivalecagir.com 是代客泊车
    # 服务公司、arccnc.com.tr 是 CNC 路由器设备公司、
    # adsreklam.com.tr 是广告代理公司、furkanotomatikkapi.com 是
    # 自动门系统公司，均为联系方式/WhatsApp 型企业官网；
    # vozohealth.com（Vozo EHR）是医疗诊所 EHR/RCM SaaS 落地页
    # （带应用商店与定价信号），无浏览器即开即用工具。均整域拦；
    # 离线验过全库 8634 条各仅命中本条，0 误伤
    "hizlivalecagir.com",
    "arccnc.com.tr",
    "adsreklam.com.tr",
    "furkanotomatikkapi.com",
    "vozohealth.com",
    # 2026-12-17 17:37 CST 轮新到 5 条人工审补封（实测确认）：
    # Clayre（tryclayre.com）是代运营社交媒体的 done-for-you
    # 服务落地页（waitlist），无浏览器即开即用工具，整域拦；
    # 离线验过全库仅命中本条，0 误伤
    "tryclayre.com",
    # 2026-12-17 16:07 CST 轮热点榜人工审补封（实测确认）：
    # Mailspring 2.0（getmailspring.com）是需下载安装的桌面
    # 邮件客户端，链接页为产品发布页、无浏览器即开即用工具；
    # Research AI Guide（researchaiguide.com）是 AI 研究工具
    # 对比/指南站，非可用工具本身。均整域拦；离线验过全库
    # 各仅命中本条，0 误伤
    "getmailspring.com",
    "researchaiguide.com",
    # 同轮补查日归档缺译条目人工审补封（实测确认）：
    # Faslaunch（faslaunch.com）是 AI 创业公司数据库/目录；
    # Meccha Maps（mecchamaps.com）是游戏攻略指南站；
    # Aina Ring（aina.com）、Vocci（vocci.ai）是智能戒指
    # 硬件产品页；Plumbline（plumblinesecurity.com）是
    # MCP 服务器托管服务；Ateve（ateve.ai）是给 AI 用的
    # 实时数据 API 平台；Perfai（perfai.ai）是自主代理
    # 安全测试服务。均无浏览器即开即用工具控件，整域拦；
    # 离线验过全库各仅命中本条，0 误伤
    "faslaunch.com",
    "mecchamaps.com",
    "aina.com",
    "vocci.ai",
    "plumblinesecurity.com",
    "ateve.ai",
    "perfai.ai",
    # 同轮新放行条目人工审补封（实测确认）：Expat Radar
    # Spain（expatradar.es）是西班牙移居指数与外籍人士
    # 目录数据站；YourQ（yourq.net）是关系契合度问答
    # 测评。均非可用工具，整域拦；离线验过全库各仅命中
    # 本条，0 误伤
    "expatradar.es",
    "yourq.net",
    # 同轮积压放行条目人工审补封（实测确认）：GoldStarred
    # （goldstarred.com）是线上商家点评站；Hey Holly
    # （heyholly.ai）是给英国技工与小商家的 AI 代接电话
    # 服务。均非浏览器即开即用工具，整域拦；离线验过全库
    # 各仅命中本条，0 误伤
    "goldstarred.com",
    "heyholly.ai",
    # 2026-12-17 15:37 CST 轮新到人工审补封（实测确认）：
    # Trustline（trustline.app）是给 AI 代理用的电子签名
    # MCP/REST API 服务落地页；DataFlirt（dataflirt.com）
    # 是网页抓取 API/MCP/托管抓取平台。均无浏览器即开
    # 即用工具控件，整域拦；离线验过全库 8615 条各仅
    # 命中本条，0 误伤
    "trustline.app",
    "dataflirt.com",
    # 2026-12-17 14:37 CST 轮新到人工审补封（实测确认）：
    # Deployz（deployz.dev）是把 SaaS 部署到客户 AWS
    # 账户的 B2B 服务落地页，无浏览器即开即用工具
    # 控件，整域拦；离线验过全库 8620 条仅命中本条，
    # 0 误伤
    "deployz.dev",
    # 2026-12-18 07:07 PST 轮被拦后主聊人工审补封：
    # ROM 实现页、赛车模拟游戏、重力玩具、事故地图查看页、
    # 研究图解内容页、时区 API、学习应用落地页，均非工具
    "openii.gs",
    "open-racer.com",
    "modjolt.github.io",
    "truckdefendant.com",
    "picstract.com",
    "focused-edu.vercel.app",
    # 2026-12-18 02:37 PST 轮被拦后主聊人工审补封：
    # 温室公司/自动门公司/建站公司官网、攀爬游戏、驾驶模拟游戏、
    # SaaS 落地页、本地推理服务、世界统计查看页、VPN 服务，均非工具
    "mirzatarim.com",
    "metoks.com",
    "ectasarim.com",
    "plouf.bazia.dev",
    "metergraph.dev",
    "drive.getbutterfly.com",
    "infercloud.brassinai.com",
    "onestats.org",
    "petrovich.party",
    # 2026-12-17 12:07 CST 轮新到人工审补封（实测确认）：
    # OniConnect（oniconnectrmm.com）是监控 Windows 电脑的
    # RMM 服务，需在被监控电脑装代理，非浏览器即开即用
    # 工具，整域拦；离线验过全库 8634 条仅命中本条，0 误伤
    "oniconnectrmm.com",
    # 2026-12-17 04:37 CST 轮新到 6 条人工审补封（实测确认）：
    # LinkDR（linkdr.com）是按条售卖编辑外链的服务，非
    # 自助浏览器工具；Gradient Garden（gradientgarden.com）
    # 是给 AI 的游戏乐园/纯娱乐实验。均整域拦；两域离线
    # 验过全库 8749 条各仅命中本条，0 误伤
    "linkdr.com",
    "gradientgarden.com",
    # 2026-12-16 22:37 CST 轮新到手审补封（实测确认）：
    # ColoTycoon（colotycoon.com）是数据中心经营纯游戏；
    # Stealthbox（wooten-labs.com）是需本地安装的 AI
    # 代理浏览器；Stand-In TV（psk-intellect.com）带
    # Mac 下载信号；Doodle Duet（gameplayer2.com）是
    # 双人盲画纯游戏；LittleReply（littlereply.com）是
    # 表单后端服务落地页；Calex（calex-app.shibao.dev）
    # 是 CalDAV/CardDAV 服务器。均非浏览器即开即用
    # 工具，整域拦；六域离线验过全库 8820 条各仅命中
    # 本条，0 误伤
    "colotycoon.com",
    "wooten-labs.com",
    "psk-intellect.com",
    "gameplayer2.com",
    "littlereply.com",
    "calex-app.shibao.dev",
    # 2026-12-16 21:37 CST 轮新到手审补封（实测确认）：
    # Agenz（agenz.co.in）是品牌故事代理落地页，无即开
    # 即用工具；stift（stift.ink）带 CLI/安装信号，非
    # 浏览器工具；The Spark（spark.ethanchiu.io）是互动
    # 短片，非工具。三域离线验过全库各仅命中本条，0 误伤
    "agenz.co.in",
    "stift.ink",
    "spark.ethanchiu.io",
    # 2026-12-16 19:07 CST 轮新到自查补封（实测确认）：
    # Qmetrics（qmetrics.net，HN Show 新到）是开源替代
    # 软件目录站，属目录页不收；Kica（kica.dev，HN Show
    # 新到）是搜索/抓取 API 与远程 MCP 平台，属纯 API
    # 平台；Positron Flux（positronflux.com，HN Show 新到）
    # 是工程交付指标 SaaS 落地页（预约演示/注册），无
    # 即开即用工具；Clypy Teams（clypy.app，Product Hunt
    # 新到）是 Mac/Windows/Linux/iPhone/Android 跨平台
    # 应用，需下载安装。四域名离线验过全库 8787 条各仅
    # 命中本条（Clypy 库内为 PH 链接、解析后命中），0 误伤
    "qmetrics.net",
    # 同轮二次生成新放行补封：SightPrice（sightprice.com）
    # 是面向独立酒店的房价监测 SaaS 服务落地页（注册/
    # 每日报告），无即开即用浏览器工具，整域拦
    "sightprice.com",
    # 同轮 Ignlab 批量新到 41 条人工审补封（实测确认）：
    # Review WiZZard 企业名录、Giraffe Hosting 主机服务、
    # Hypeless 股市新闻、Optanik 三站 IT SaaS/RMM 远程
    # 桌面、One More Hand 扑克谜题纯游戏、LoftChats
    # Chrome/Edge 扩展、fitorgOS 健身房管理软件、
    # SCMSigma 制造 ERP SaaS、CoreMate AI 获客服务，
    # 均非浏览器即开即用工具，整域拦；各域离线验过
    # 全库仅命中本条，0 误伤
    "reviewwizzard.com",
    "giraffehosting.co.uk",
    "hypeless.in",
    "optanikkeyring.com",
    "optaniksupport.com",
    "optanik.com",
    "playonemorehand.com",
    "loftchats.pages.dev",
    "fitorgos.de",
    "scmsigma.com",
    "core-mate.com",
    # 同轮积压放行第二批人工审补封（实测确认）：
    # WordSearchPal 单词搜索谜题游戏、Homaster 楼宇
    # 委员会应用、SquishyLoop 解压小游戏、Bidvix
    # AI 增长服务落地页、DropManual 游戏攻略计算站、
    # Oralumia 生肖测评内容站、DevPulse AI 开发者
    # 新闻资源站，均非浏览器即开即用工具，整域拦
    "wordsearchpal.com",
    "homaster.co.il",
    "squishyloop.com",
    "bidvix.com",
    "dropmanual.com",
    "oralumia.com",
    "godevpulseai.com",
    "kica.dev",
    "positronflux.com",
    "clypy.app",
    # 2026-12-16 18:37 CST 轮新到自查补封（实测确认）：
    # KnackHound（knackhound.online，MakerHunt 新到）是
    # AI 编码 agent 技能目录/检索站，技能须装进 agent
    # 才能用，按目录页不收口径整域拦（同 skilltrove.dev
    # 先例）；OutPost AI（recruitoutpost.com，MakerHunt
    # 新到）是海外招聘服务落地页，无可用浏览器工具；
    # OtterAPI（otterapi.top，MakerHunt 新到）是按量付费
    # AI API 网关，属纯 API 平台；Cymothoe（cymothoe.eu，
    # HN Show 新到）是学航海的互动手册/教程内容站，
    # 以阅读为主、没有能直接用的工具（同 Headstart
    # 互动教程先例）。四条均混入热点榜；离线验过全库
    # 8788 条，四域名各仅命中本条，0 误伤
    "knackhound.online",
    "recruitoutpost.com",
    "otterapi.top",
    "cymothoe.eu",
    # 同轮积压放行补封：LarkTune（larktune.com，HN Show
    # 11-20 旧条目，本轮探查第 29 次尝试才放行）是歌曲/
    # 艺人聆听落地页，页面无任何可用工具控件，属内容页
    # 不是工具。离线验过全库 8787 条仅命中本条，0 误伤
    "larktune.com",
    # 2026-12-16 15:07 CST 轮新到自查补封（实测确认）：
    # drcnotify（drcnotify.com，MakerHunt 新到）是短信/
    # WhatsApp/OTP 消息服务落地页，页面无可用浏览器工具，
    # 属纯服务/API 平台，整域拦。离线验过全库 8737 条，
    # 该域名仅命中本条，0 误伤
    "drcnotify.com",
    # 同轮二次生成新到：TrendMeme（trendmeme.net，MakerHunt）
    # 是每日梗图趋势榜内容站，点开是浏览榜单、没有生成工具，
    # 整域拦。离线验过全库 8740 条仅命中本条，0 误伤
    "trendmeme.net",
    # 2026-12-16 14:07 CST 轮新到自查补封（实测确认）：
    # iGaming Procurement / Shortlist / Vendors
    # （igamingprocurement.com、igamingshortlist.com、
    # igamingvendors.si，MakerHunt 同批新到、两条混入热点榜）
    # 均为博彩供应商目录/名单站，点开是浏览供应商列表，
    # 没有能直接用的浏览器工具，按“不收目录页”整域拦。
    # 离线验过全库 8738 条，三域名仅命中这 3 条，0 误伤；
    # 同轮二次生成又到同批 igamingsourcing.com（iGaming
    # Sourcing），同为供应商目录站，一并整域拦，离线验过
    # 全库 8739 条仅命中本条
    "igamingprocurement.com",
    "igamingshortlist.com",
    "igamingvendors.si",
    "igamingsourcing.com",
    # 2026-12-16 12:37 CST 轮新到自查补封（实测确认）：
    # ShahPlay（shahplay.ru，MakerHunt 新到）是在线国际
    # 象棋对弈站，属纯游戏，不是工具。离线验过全库
    # 8740 条，该域名仅命中本条，0 误伤
    "shahplay.ru",
    # 2026-12-16 11:07 CST 轮新到自查补封（实测确认）：
    # Michael Nugent DDS（thepasadenatexasdentist.com，
    # MakerHunt 新到，混入热点榜）是牙科诊所服务落地页，
    # 没有点开就能用的浏览器工具。离线验过全库 8736 条，
    # 该域名仅命中本条，0 误伤
    "thepasadenatexasdentist.com",
    # 2026-12-16 10:07 CST 轮新到自查补封（实测确认）：
    # AIGoCode（aigocode.net，MakerHunt 新到，混入热点榜）
    # 是面向编码模型的 API 中转平台，站内为模型列表、
    # 定价、控制台与 API key 管理，没有点开就能用的
    # 浏览器工具。离线验过全库 8743 条，该域名仅命中
    # 本条，0 误伤
    "aigocode.net",
    # 2026-12-16 08:07 CST 轮新到自查补封（实测确认）：
    # AUTOMATER.ai（automater.ai，MakerHunt 新到，混入热点
    # 第 1 位）是桌面/移动端应用套件，托盘面板与桌面工作区
    # 须在本机安装运行，不是点开就能用的浏览器工具；
    # Mantis（mantis.kulku.eu，HN Show 新到）源站简介自述
    # 为猜测所想物品的推荐小游戏，属纯游戏。离线验过全库
    # 8911 条，两域名各仅命中本条，0 误伤
    "automater.ai",
    "mantis.kulku.eu",
    # 2026-12-16 07:07 CST 轮新到自查补封（实测确认）：
    # Polydag（polydag.com，HN Show 新到）只有 AI 工作流
    # 编译器营销落地页、无应用入口，点开没有能直接用的
    # 浏览器工具；Genaul（genaul.com，HN Show 新到）是
    # 欧洲科技职位目录站，核心是职位列表而非工具。
    # 离线验过全库 9014 条，两域名各仅命中本条，0 误伤
    "polydag.com",
    "genaul.com",
    # 2026-12-16 05:07 CST 轮新到自查补封（实测确认）：
    # PromotEdge（promotedge.com，MakerHunt 新到）是印度
    # 数字营销代理公司服务站，只有营销服务介绍与咨询，
    # 没有点开就能用的浏览器工具，本轮混入热点榜第 9 位。
    # 离线验过全库 9173 条，该域名仅命中本条，0 误伤
    "promotedge.com",
    # 2026-12-16 02:07 CST 轮新到自查补封（探查实测确认）：
    # Forever Vent（forevervent.com，MakerHunt 新到）是凤凰城
    # 本地风管/烘干机排气管清洁服务落地页，只有预约与报价，
    # 没有点开就能用的浏览器工具，本轮混入热点榜第 2 位。
    # 同轮另一新到 Desi Machines 为工程机械比价/参数对比
    # 工具，保留并补翻译
    "forevervent.com",
    # 2026-12-15 每日流量轮新到自查补封（curl 实测确认）：
    # Infotronicx（infotronicx.com，MakerHunt 新到）是印度
    # 企业软件公司官网，卖 RFID/IoT/ERP/CMMS 等企业系统、
    # 页上只有 Request a demo，没有点开就能用的浏览器工具，
    # 本轮已混入热点榜第 4 位。离线验过全库，该域名仅命中
    # 本条，0 误伤
    "infotronicx.com",
    # 2026-12-15 16:07 CST 轮新到自查补封（browser.open 实测
    # 确认，本轮探查新放行 8 条 Product Hunt 条目，逐条核查后
    # 拦下 2 条）：Karpo Land（karpo.land）是 AI 智能体的社交
    # 协作网络，页面明示 API only、no browser，人点开没有能
    # 直接用的浏览器工具；SciSpace API（platform.scispace.com）
    # 是纯 API 平台，靠 API key 调用检索与生成报告，页上没有
    # 浏览器工具界面（只封 platform 子域，不封 scispace.com
    # 主站）。离线验过全库 9986 条，两域名各仅命中本条，
    # 0 误伤。同轮其余 6 条（Klex Bots 云端 AI 同事、
    # TurnShift 团队排班、Agent Max 动画生成、notarity 在线
    # 公证、Rook-1 代码安全扫描、AgentJam 智能体内置聊天派活）
    # 均为可直接用的网页工具，保留并补翻译
    "karpo.land",
    "platform.scispace.com",
    # 同轮第二次生成探查又放行 5 条，逐条核查后另拦 1 条：
    # Aglit AI（aglit.ai）自述在 Mac 和 Windows 上用 CLI 跑
    # AI 智能体，须在本地设备安装运行，不是点开就能用的
    # 浏览器工具。离线验过全库，该域名仅命中本条，0 误伤。
    # 同轮其余 4 条（Supercedric 语音引导上手、MailCheap
    # 邮件通讯、HeatmapSEO 地图排名热力图、GoSearch 企业
    # 搜索助手）均为可直接用的网页工具，保留并补翻译
    "aglit.ai",
    # 2026-12-15 08:37 CST 轮新到自查补封（browser.open 实测
    # 确认，本轮探查新放行 3 条，逐条核查后拦下 2 条）：
    # AccountPVA（accountpva.com）是售卖 TikTok、Gmail 等
    # 手机验证账号的商店，页上只有下单买账号、没有能直接用
    # 的工具，本轮已混入热点榜第 10 位；Better Launch
    # （betterlaunch.co）是产品发布目录站，首页罗列各家产品
    # 供提交曝光，按“不收目录页”拦。离线验过全库 9935 条，
    # 两域名各仅命中本条，0 误伤
    "accountpva.com",
    "betterlaunch.co",
    # 2026-12-15 08:07 CST 轮新到自查补封（首页实测确认，本轮
    # 探查新放行 19 条 12-08 DevHunt 旧条目 + 5 条新到，逐条核查
    # 后拦下 10 条）：Best Launch Directories
    # （bestlaunchdirectories.com）是发布目录的目录/对比站；
    # Voicetrail（voicetrail.app）自述 "It's a browser
    # extension"，须装扩展录制；ferritor（ferritor.dev）是须
    # 自行部署的密钥管理服务文档站；Fricle（fricle.com）是须
    # 下载的浏览器应用；Orbis by Ashvya（orbisbyashvya.com）
    # 是数字营销代运营机构；Project Overworld
    # （projectoverworld.com）与 Draft Dawg（draftdawg.app）
    # 分别是地球多人游戏与 NBA 每日答题游戏，纯游戏；
    # Importly（importly.io）与 SocialAPIs（socialapis.io）
    # 是只能经 API/MCP 调用的纯 API 平台，页上没有浏览器工具
    # 界面；Kadmo（kadmo.ai）自述 self-hosted agents、须在
    # 自家 Docker/Kubernetes 跑。离线验过全库 9935 条，10 个
    # 域名各仅命中本条，0 误伤；其中纯游戏 2 条与 Orbis 已
    # 混入本轮热点榜
    "bestlaunchdirectories.com",
    "voicetrail.app",
    "ferritor.dev",
    "fricle.com",
    "orbisbyashvya.com",
    "projectoverworld.com",
    "draftdawg.app",
    "importly.io",
    "socialapis.io",
    "kadmo.ai",
    # 同轮第二次生成探查又放行 13 条 12-08 DevHunt 旧条目，
    # 逐条核查后另拦 2 条：OnVeris（onveris.com）是私有企业
    # AI 部署产品，主推 Private AI Deployment 与专业服务、
    # 预约演示，没有能直接用的浏览器工具；ScanSocial
    # （scansocial.com）是社交媒体历史数据 API，只能经 API
    # 取数。离线验过全库 9934 条，两域名各仅命中本条，0 误伤
    "onveris.com",
    "scansocial.com",
    # 同轮第三次生成探查又放行 7 条 12-08 DevHunt 旧条目，
    # 逐条核查后另拦 1 条：In Links We Trust
    # （inlinkswetrust.com）是创始人互换文章与外链的目录站，
    # 提交产品换一条外链，没有能直接用的工具；离线验过全库
    # 9934 条，仅命中本条，0 误伤
    "inlinkswetrust.com",
    # 2026-12-15 03:37 CST 轮新到自查补封（browser.open 实测
    # 确认）：Agentfoil（agentfoil.com）是 AI 智能体自签收藏卡
    # 的小实验，卡片经 API 提交、限量版付费购买，页上没有访客
    # 能直接用的工具，按“只收能直接用的工具网站”拦；本轮已混入
    # 热点榜，离线验过全库 9830 条，仅命中本条，0 误伤
    "agentfoil.com",
    # 2026-12-14 23:07 CST 轮新到自查补封（browser.open 实测
    # 确认）：LiteDAW（litedaw.com）官网明写“Free for iPhone,
    # iPad & Android”“The real studio. On your phone”，是手机
    # 录音应用，网页只是落地页、没有能在浏览器里直接用的工具，
    # 按“不收桌面/手机应用”拦；本轮已混入热点榜，探查误放行
    "litedaw.com",
    # 2026-12-14 21:37 CST 轮新到自查补封（browser.open 实测
    # 确认）：Wall of Decks（wallofdecks.com）是 pre-seed/seed
    # 融资 pitch deck 内容库（265 份 deck 拆成幻灯片按章节浏览，
    # 附 pitch deck 指南文章），本身不提供能直接用的工具，
    # 按“不收目录页/内容库”拦；本轮已混入热点榜，离线验过
    # 全库 9765 条，仅命中本条，0 误伤
    "wallofdecks.com",
    # 2026-12-14 21:07 CST 轮新到自查补封（browser.open 实测
    # 确认）：Kinference（kinference.ai）是 Kubernetes + vLLM
    # 推理控制面，官网自述为 standard Kubernetes deployment、
    # 随附 Helm charts，须部署到自家集群才能用，页上没有能
    # 直接在浏览器里用的工具界面；按“不收自托管工具”口径拦。
    # 本轮已混入热点榜第 8 位
    "kinference.ai",
    # 2026-12-14 14:37 CST 轮第二批新到自查补封（重生成时探查
    # 又放行一批，源站摘要与 browser.open 实测确认）：IRON NEST
    # Run Guide（ironnest.quest）是游戏攻略与 mod 笔记站；
    # Silver Palace Interactive Map
    # （silverpalaceinteractivemap.space）是游戏战利品路线互动
    # 地图与清单，按“不收游戏攻略/地图”拦；Boost My Business AI
    # （boostmylocalbusiness.ai）自述是迪拜数字营销机构，卖
    # AI SEO/获客代运营服务，没有能直接用的工具；ByteSun.cloud
    # （bytesun.cloud）是云主机/VPS/独立服务器售卖页；
    # AskCrawl（askcrawl.com）自述是 AI 回答数据 API，只能经
    # API/MCP 调用、按回答付费，页上没有浏览器工具界面，按
    # “不收纯 API 平台”拦。以上均已混入当日时间线
    "ironnest.quest",
    "silverpalaceinteractivemap.space",
    "boostmylocalbusiness.ai",
    "bytesun.cloud",
    "askcrawl.com",
    # 2026-12-14 14:37 CST 轮新到自查补封（browser.open/搜索实测
    # 确认）：Kitline（kitline.apps.grok.bot）是 21 个付费小工具的
    # 目录/售卖页，须注册后每个 $9 购买才能用，落地页本身不是能
    # 直接用的工具，只封该子域名；FitPlan Pro 链到 Whop
    # （whop.com）市场商品页、PDF Supplier Price List Extractor
    # 链到 Apify（apify.com）Actor 市场页，都是市场售卖/目录页，
    # 与已封的 gumroad.com、appsumo.com 同类；OS X Stats Nano
    # （hefeicoder.github.io）是 macOS 菜单栏系统监控，须下载 DMG
    # 或 Homebrew 安装，title_gate 同步补 menu bar 规则（离线验过
    # 全库 9693 条，标题含 menu bar 共 21 条，全是桌面应用，
    # 0 误伤），只封该子域名；Chargerless Ray
    # （getchargerless.com）是太阳能健康追踪手环硬件预售页
    # （$219 起、2027 年 1 月发货），不是网页工具。Kitline 本轮
    # 已混入热点榜第 1 位，其余在热点榜/当日时间线
    "kitline.apps.grok.bot",
    "whop.com",
    "apify.com",
    "hefeicoder.github.io",
    "getchargerless.com",
    # 2026-12-14 10:37 CST 轮新到自查补封（browser.open 实测确认）：
    # SuggestAPI（suggestapi.com）是给电商搜索加意图理解的 API
    # 层产品营销页，须接入自家搜索栈才能用，浏览器里没有能直接
    # 用的工具界面，按“不收营销页/API 集成产品”拦；全库仅命中
    # 本条，0 误伤
    "suggestapi.com",
    # 2026-12-14 09:37 CST 轮自查补封（browser.open 实测确认）：
    # Deeni（joindeeni.com）是 iPhone/iPad 应用的下载落地页
    # （标题自述 "for iPhone"、主推 Download on the App Store、
    # "free to download"），核心功能在手机应用里、网页本身不是
    # 能直接用的工具，按“不收手机应用”拦；本轮第二次生成时
    # 探查新放行这条 12-07 旧条目，离线验过全库 9619 条，
    # 仅命中本条，0 误伤
    "joindeeni.com",
    # 2026-12-14 09:07 CST 轮新到自查补封（实测首页确认，
    # ListBulb 周日批量混入热点榜）：Floxolab（floxolab.com）
    # 自述 Technical SEO & Automation Agency，是代运营机构
    # 服务页，没有能直接用的工具；AppFinder（appfinder.tech）
    # 是按功能找/比软件的目录站；Stackboo（stackboo.com）是
    # 产品投票排行榜/目录；PureMail（puremail.ai）卖 Google
    # Workspace 与 Microsoft 365 冷邮件邮箱与群发服务，是
    # 售卖服务页，点开没有浏览器工具界面。均按“不收目录页/
    # 营销服务页”拦。同轮探查新放行的旧条目 Ftify
    # （ftify.com）自述 Free SaaS & Startup Directory，
    # 投票排名的产品目录，同样拦
    "floxolab.com",
    "appfinder.tech",
    "stackboo.com",
    "puremail.ai",
    "ftify.com",
    # 2026-12-14 08:07 CST 轮新到自查补封：Eidon Argus
    # （eidonlabsinc.com）标题自述是与 Defender 并行的 Windows
    # 杀毒软件，须下载安装到本机才能用，不是点开就能用的浏览器
    # 工具，按“不收桌面应用”拦；本轮新到已混入热点榜。title_gate
    # 同步补“平台 + antivirus”规则（离线验过全库 9596 条，标题
    # 含 antivirus 仅本条，0 误伤；在线病毒扫描类网页工具标题
    # 不带平台名，不受影响）
    "eidonlabsinc.com",
    # 2026-12-14 04:37 CST 轮新到自查补封（browser.open 实测确认）：
    # Games Kingdom（gameskingdom.web.app）是在线免费游戏门户，
    # 自述可搜索 3.8 万多款游戏，纯游戏目录、不是工具，按游戏
    # 口径拦，只封该子域名；IndiePvP（indiepvp.com）自述是独立
    # 创业项目的 directory and voting arena，只能浏览、投票和
    # 提交项目进榜单，没有能直接用的工具，按“不收目录页”拦。
    # 两条本轮新到均已混入热点榜
    "gameskingdom.web.app",
    "indiepvp.com",
    # 2026-12-13 23:37 CST 轮新到自查补封：Bylaw（bylaw.cloud）
    # 是写 Azure Policy 的 PowerShell 模块，须从 PowerShell
    # Gallery 安装到本地 PowerShell 7.2+ 才能用，官网只是
    # 介绍与代码示例页，浏览器里没有能直接用的工具，按
    # “不收需下载安装的工具”拦；本轮新到已混入热点榜
    "bylaw.cloud",
    # 2026-12-12 19:37 CST 轮新到自查补封：Wantmade
    # （wantmade.ai）：输入一句话描述、预览设计后下单定制
    # T 恤/卫衣/外套的服装电商，作者自述是“颠倒电商”；设计
    # 预览只是下单配置器，产出只能购买实物、不能导出使用，
    # 不是能直接用的工具网站，按售卖/电商页拦，已混入热点榜
    "wantmade.ai",
    # 2026-12-12 18:37 CST 轮新到自查补封：Your Healthcare
    # Directory（yourhealthcaredirectory.co.uk）：英国医疗服务
    # 目录站，按服务/地点搜索 GP、诊所、药房等机构列表，不是
    # 能直接用的工具，按“不收目录页”拦
    "yourhealthcaredirectory.co.uk",
    # 2026-12-12 16:07 CST 轮第二批新到自查补封（重生成时 Ignlab
    # 又涌入一批）：源站摘要与 browser.open 实测确认——
    # FogliFoto（iamaiforge.pages.dev）：离线 Windows 照片目录应用，
    # 需下载安装（同子域名 riparodesk-mini 亦为 Windows 应用），
    # 按“不收桌面应用”拦，只封该子域名；JiPuzzle（jipuzzle.com）：
    # 在线拼图游戏，纯游戏不算工具；RankedAITool（rankedaitool.com）：
    # 自述 AI tools directory，按“不收目录页”拦，已混入热点榜；
    # Anime Pixel Legends Guide（animepixellegends.guide）：游戏
    # 装备/阵容/兑换码攻略站，按“不收游戏攻略”拦，已混入热点榜；
    # FluidRWA（fluidrwa.com）：Web3/代币化/AI 基础设施供应商查找
    # 对比目录；CybersecurityFirms.co（cybersecurityfirms.co）：按
    # 服务/地点对比网络安全公司的目录；KitMCP（kitmcp.com）：MCP
    # 配置片段与上手指南合集，只能照抄配置去本地跑，按“不收指南/
    # 目录”拦，已混入热点榜；SecurityVault（securityvault.io）：
    # 企业安全平台营销页，通篇示意场景、须联系工程师，没有能直接
    # 用的工具界面，按“不收营销页”拦；Christmas With Friends
    # （christmaswithfriends.org）：朋友一起装饰 3D 圣诞树、每天拆
    # 一份密封礼物的娱乐页，不是工具，按纯娱乐/游戏口径拦
    "iamaiforge.pages.dev",
    "jipuzzle.com",
    "rankedaitool.com",
    "animepixellegends.guide",
    "fluidrwa.com",
    "cybersecurityfirms.co",
    "kitmcp.com",
    "securityvault.io",
    "christmaswithfriends.org",
    # 2026-12-12 16:07 CST 轮自查补封：browser.open 实测确认——
    # Jev TypeSafe（jevtypesafe.org）：非官方第三方托管的 Jev 决策
    # API，卖预付费 jv_live_ key 按 token 计费，首页 playground 只是
    # 卖 API 的演示，按“不收纯 API 平台/仿站售卖页”拦，已混入本轮
    # 热点榜；CoinPulseHQ（coinpulsehq.com）：加密新闻站（Newsroom、
    # Press Release、行情榜），按“不收新闻”拦；Web Author HTML
    # Plus（webplus.org.uk）：Linux 桌面 HTML 编辑器，需下载安装，
    # 按“不收桌面应用”拦；VolleyballTV（volleyballtv.net）：排球
    # 赛事中心（联赛、赛程、比分、比赛视频），不是工具，按“不收
    # 资讯/赛事站”拦；AI Science Tracker（aisciencetracker.org）：
    # AI 科学发现目录/数据库，只能浏览筛选发现条目，按“不收目录
    # 页”拦，已混入本轮热点榜；TradingLookup（tradinglookup.com）：
    # prop firm/经纪商/交易所对比目录（联盟链接变现，计算器只是
    # 附属），按“不收目录页”拦；World Wide SEO（worldwideseo.co）：
    # 自称 SEO Agency Directory，按城市浏览机构档案，按“不收目录
    # 页”拦；Customable.ai（customable.ai）：商业应用与 AI agent
    # 售卖市场，买源码自托管部署，按“不收市场/自托管”拦；The
    # Jewish Lookout（thejewishlookout.com）：旅行指南与地点目录
    # （Place directory），按“不收目录页/指南”拦；M2M Sentinel
    # （m2msentinel.com）：付费集成修复服务（$299 Fix）加 Base 合约
    # API，点开没有浏览器工具界面，按“不收服务页/纯 API”拦；
    # I ❤️ PETs（i-love-pets.github.io）：隐私增强技术实战指南
    # （field guide），是阅读内容不是工具，按“不收文章/指南”拦，
    # 只封该子域名，不影响 github.io 上其他工具站。以上均已混入
    # 本轮当日时间线（Jev、AI Science Tracker 在热点榜）
    "jevtypesafe.org",
    "coinpulsehq.com",
    "webplus.org.uk",
    "volleyballtv.net",
    "aisciencetracker.org",
    "tradinglookup.com",
    "worldwideseo.co",
    "customable.ai",
    "thejewishlookout.com",
    "m2msentinel.com",
    "i-love-pets.github.io",
    # 2026-12-12 14:07 CST 轮自查补封：browser.open 实测确认——
    # CleanJobData（cleanjobdata.com）：职位数据 REST API 服务
    # （一个端点查去重后的 ATS 职位，须注册拿 API key 用 Bearer
    # 鉴权调用、按月付费），链接指向 API 营销首页，点开没有能直接
    # 在浏览器里用的工具界面，按“不收纯 API 平台”拦；已混入本轮
    # 热点榜
    "cleanjobdata.com",
    # 2026-12-12 06:37 CST 轮自查补封：标题自述确认——
    # Cut-the-grass（cut-the-grass.pages.dev）：免费多人增量游戏，
    # 纯游戏不算工具，按游戏口径拦；已混入本轮热点榜。只封该子域名，
    # 不影响 pages.dev 上其他工具站
    "cut-the-grass.pages.dev",
    # 2026-12-12 01:07 CST 轮自查补封：browser.open 实测确认——
    # SearchCon（searchcon.co）：托管 MCP 连接器，把 Search Console/
    # GA4/Bing 数据接进 Claude、ChatGPT 等 AI 应用里问，网站本身
    # 没有能直接用的工具界面，按纯 API/MCP 平台口径拦；
    # The Repo Dude（therepodude.com）：自述是按任务整理的 GitHub
    # 开源项目目录（independent directory of GitHub projects），
    # 只能浏览比较仓库条目，按“不收目录页”拦；两条均已混入本轮
    # 热点榜
    "searchcon.co",
    "therepodude.com",
    # 2026-12-11 20:07 CST 轮自查补封：browser.open 实测确认——
    # LinkStone（linkstone.org）：站外 SEO 外链代做服务（人工 guest
    # posts、niche edits、digital PR，按条付费下单），首页库存搜索只是
    # 选购目录，不是能直接用的工具，按“不收营销页/服务页”拦；已混入
    # 当日时间线
    "linkstone.org",
    # 2026-12-11 19:37 CST 轮自查补封：browser.open 实测确认——
    # FileFerret（fileferret.net）：Windows 桌面文件搜索程序，搜本机
    # 硬盘、恢复已删除文件、监控文件变化，需下载安装，不是浏览器里
    # 能直接用的工具，按“不收桌面应用/需下载”拦；已混入本轮热点榜
    "fileferret.net",
    # 2026-12-11 19:37 CST 轮自查补封：源站摘要确认——
    # EastRouter（eastrouter.com）：纯 API 平台，一个 key 调 GLM、
    # Kimi、DeepSeek、MiniMax 接口，只有端点和预付费计费，没有浏览
    # 器工具界面，按纯 API 口径拦；已混入当日时间线
    "eastrouter.com",
    # 2026-12-11 00:37 CST 轮自查补封：浏览器实测确认——
    # Krea 2（krea-2.pro）：自称“this independent website”的 Krea 2
    # 仿站，并非官方 krea.ai，整站是营销文案 + 卖点数套餐
    # （$9.9–$44.9/月、每月出图上限），按“不收仿站/售卖页”拦；
    # 已混入本轮热点榜
    "krea-2.pro",
    # 2026-12-11 00:37 CST 轮自查补封：curl 实测确认——
    # Utmost Interest（utmostinterest.com）：自述“We read all of it.
    # You read the best of it.”，是人工精选文章阅读站（贴链接投稿、
    # 按人/主题聚合文章），不是能直接用的工具，按“不收文章/新闻站”拦；
    # 已混入本轮热点榜
    "utmostinterest.com",
    # 2026-12-11 00:37 CST 轮自查补封：curl 实测确认——
    # FundedThisWeek（fundedthisweek.com）：融资新闻榜（"31 Startups
    # That Just Raised"、每周融资列表 + 订阅提醒），是新闻资讯站，
    # 不是能直接用的工具，按“不收新闻”拦；已混入本轮热点榜
    "fundedthisweek.com",
    # 2026-12-11 04:07 CST 轮自查补封：curl 实测确认——
    # Merrai（merrai.co）：官网是等候名单/注册页（Sign up for early
    # access），点开没有能直接在浏览器里用的工具界面；HN 原文还写明需
    # 下载 Mac 桌面应用（Merrai Desktop.dmg），按“不收营销页/需下载”
    # 拦；已混入本轮热点榜
    "merrai.co",
    # 2026-12-11 04:07 CST 轮自查补封：curl 实测确认——
    # Ecom Agent OS（ecomagents.ai）：跳转到 Headcount AI 售卖页（一次性
    # 付费 ₹2,999 解锁 42 个营销智能体），纯付费售卖页，点开没有任何能
    # 直接在浏览器里用的工具界面，按“不收营销页/售卖页”拦；已混入本轮
    # 热点榜
    "ecomagents.ai",
    # 2026-12-11 04:07 CST 轮自查补封：curl 实测确认——
    # Wrenfield（wrenfield.excom.dev）：家具电商演示店（商品、购物车、
    # 结账），不是工具网站，按“不收电商/演示店”拦；已混入本轮热点榜
    "wrenfield.excom.dev",
    # 2026-12-10 22:37 CST 轮自查补封：浏览器实测确认——
    # Puzzle Answer Today（puzzleanswertoday.com）：LinkedIn Queens
    # 谜题答案站 + 可玩的 Queens 谜题游戏（720 块棋盘、每日谜题），纯游戏
    # / 游戏答案站，按“纯游戏不算工具”拦；已混入本轮热点榜
    "puzzleanswertoday.com",
    # 2026-12-10 22:37 CST 轮自查补封：浏览器实测确认——
    # Quantar Network（quantarnetwork.com）：抗量子 Layer-1 区块链项目
    # 营销/募资页（种子轮 $2.5M、QTR 代币、路线图、可下载钱包），点开
    # 没有任何能直接在浏览器里用的工具界面，按“不收营销页”拦
    "quantarnetwork.com",
    # 2026-12-10 17:07 CST 轮自查补封：curl 实测确认——
    # Quick Reaction Games（quick-reaction-games.com）：纯浏览器反应
    # 游戏站（Reaction Time Test、F1 Reaction Test、Aim Trainer 等），
    # 按“纯游戏不算工具”拦；已混入本轮热点榜
    "quick-reaction-games.com",
    # 2026-12-10 17:07 CST 轮自查补封：curl 实测确认——
    # Pinzo（pinzo.io）：AI 曝光与 Google 商家资料管理平台营销页，
    # 只有登录/定价/功能介绍，点开没有任何能直接在浏览器里用的工具
    # 界面，按“不收营销页/服务页”拦
    "pinzo.io",
    # 2026-12-10 17:07 CST 轮自查补封：curl 实测确认——
    # MailFlash（mailflash.org）：交易邮件 API 服务（$15/月起，需注册
    # 接 API），纯 API 平台、页上没有能直接用的工具，按“不收纯 API
    # 平台”拦；已混入本轮热点榜
    "mailflash.org",
    # 2026-12-10 17:07 CST 轮自查补封：curl 实测确认——
    # Paper Route（trypaperroute.com）：“房产内容员工”代运营服务营销页
    # （代做 Reels/轮播图、定价/登录），点开没有任何能直接在浏览器里
    # 用的工具界面，按“不收营销页/服务页”拦
    "trypaperroute.com",
    # 2026-12-10 17:07 CST 轮自查补封：curl 实测确认——
    # Game Drop Dates（gamedropdates.com）：游戏发售日资讯站（GTA 6
    # PC 发售日追踪文章），不是能直接用的工具，按“不收新闻/资讯”拦
    "gamedropdates.com",
    # 2026-12-10 17:07 CST 轮自查补封：curl 实测确认——
    # Craft RPGs（craftrpgs.com）：AI 角色扮演游戏平台（Build and Play
    # AI RPGs），纯游戏，按“纯游戏不算工具”拦
    "craftrpgs.com",
    # 2026-12-10 17:07 CST 轮自查补封：curl 实测确认——
    # Little Bites of Cocoa（littlebitesofcocoa.com）：iOS/Mac 开发技巧
    # 博客存档（文章站），按“不收文章/博客”拦；本轮已入库但未进日归档，
    # 补封防再入
    "littlebitesofcocoa.com",
    # 2026-12-10 16:37 CST 轮自查补封：browser.open 实测确认——
    # Smooth AI（trysmooth.ai）：实时会议英语助手，但明确是桌面应用
    # （“Smooth AI is a desktop app”“Virtual audio driver install
    # required”“runs right on your computer”），须下载安装才能用，按
    # “需要下载安装 / 桌面应用”拦；2026-12-10 00:07 轮入库后一直缺
    # 翻译；离线验过全库 8806 条，仅命中本条，0 误伤
    "trysmooth.ai",
    # 2026-12-10 16:37 CST 轮自查补封：browser.open 实测确认——
    # Nawtara（nawtara.com）：乐谱扫描播放器，只有 iPhone/iPad/
    # Android 应用（App Store 与 Google Play 徽章），“On your phone”，
    # 没有网页版工具，按“手机应用”拦；2026-12-10 00:07 轮入库后一直
    # 缺翻译；离线验过全库 8806 条，仅命中本条，0 误伤
    "nawtara.com",
    # 2026-12-10 16:37 CST 轮自查补封：browser.open 实测确认——
    # Trunk Dynamic CI（trunk.io）：CI 优化服务营销页，用法是注册并
    # 在仓库上装两个 GitHub App、配 API key、改工作流，链到的页上没
    # 有任何点开就能用的工具，按“需要安装配置 / 不收营销页”拦；
    # trunk.io 整站都是此类开发平台服务，封域名；2026-12-10 00:07
    # 轮入库后一直缺翻译；离线验过全库 8806 条，仅命中 Dynamic CI
    # 这一页（HN 与 PH 两个来源），0 误伤
    "trunk.io",
    # 2026-12-10 16:37 CST 轮自查补封：browser.open 实测确认——
    # Global Weather Data（global-weather-data.com）：全球气象数据站，
    # 取数方式只有 API 或下载按钮（“via API or download buttons”、
    # “Direct CSV download or API access”），首页没有点开就能用的工具
    # 界面，按“纯 API 平台 / 不收下载页”拦；2026-12-10 00:07 轮入
    # 库后一直缺翻译；离线验过全库 8806 条，仅命中本条，0 误伤
    "global-weather-data.com",
    # 2026-12-10 16:37 CST 轮自查补封：browser.open 实测确认——
    # Laminary（laminary.dev）：团队 AI 协作层营销页，产品是浏览器标
    # 签里的控制室 + MCP 连接器，但须先加入 Beta 排队等邮件通知才能
    # 用（“We let teams in a few at a time. You get an email when it's
    # your turn”），链到的首页没有任何点开就能用的工具，按“不收营销
    # 页 / 未开放使用”拦；已混入本轮首页时间线，且自 2026-12-09 入库
    # 起一直缺翻译；离线验过全库 8806 条，仅命中本条，0 误伤
    "laminary.dev",
    # 2026-12-10 16:37 CST 轮自查补封：实时浏览器实测确认——
    # Doppel AI（doppelai.co）：AI 虚拟形象视频生成营销页，整页只有
    # 营销文案、演示截图与注册/登录入口，所谓 Studio 界面是静态样机
    # 图片，没有可实际输入的文本框、上传控件或生成按钮，须创建账号
    # 后才能用，点开没有任何能直接用的工具，按“不收营销页”拦；本轮
    # 已混入热点榜；离线验过全库 8807 条，仅命中本条，0 误伤
    "doppelai.co",
    # 2026-12-10 16:37 CST 轮自查补封：browser.open 实测确认——
    # Encore（encore.dev）：后端框架 + 云部署平台营销页，用法是装 CLI、
    # 在代码里声明基础设施、连自己的 AWS/GCP 部署，首页没有任何点开
    # 就能用的工具，按“需要下载安装 / 不是工具网站”拦；本轮已混入
    # 当日归档；离线验过全库 8807 条，仅命中本条，0 误伤
    "encore.dev",
    # 2026-12-10 16:37 CST 轮自查补封：browser.open 实测确认——
    # SendMQ（sendmq.com）：纯 HTTP API 平台（后台任务队列、签名
    # Webhook、定时 Cron API），须在自己的应用里调 API 才能用，首页
    # 是营销页 + 定价，点开没有任何能直接用的工具，按“纯 API 平台”
    # 拦；本轮已混入当日归档；离线验过全库 8807 条，仅命中本条，0 误伤
    "sendmq.com",
    # 2026-12-10 16:37 CST 轮自查补封：browser.open 实测确认——
    # camelRun（camelai.com/run）：AI agent 云运行时，须改代码换
    # baseURL、拿 API key 调接口或接 MCP，页上全是 curl/SDK 示例与定
    # 价，点开没有任何能直接用的工具，按“纯 API 平台”拦；本轮已混
    # 入当日归档；camelai.com 整站都是该开发平台，封域名；离线验过
    # 全库 8807 条，仅命中本条，0 误伤
    "camelai.com",
    # 2026-12-10 16:37 CST 轮自查补封：browser.open 实测确认——
    # Kafelingo（kafelingo.com）：预约制小组外语口语课服务，须注册、
    # 按固定时间参加线上会话、订阅付费，首页只有课程介绍与定价，点开
    # 没有任何能直接用的工具，按“不是工具网站 / 服务售卖页”拦；已混
    # 入当日归档（2026-12-09 17:08 UTC 入库）；离线验过全库 8807 条，
    # 仅命中本条，0 误伤
    "kafelingo.com",
    # 2026-12-10 06:37 CST 轮自查补封：browser.open 实测确认——
    # NearAuth（nearauth.ai）：持续身份验证 SaaS，须在手机和电脑上
    # 各装 app 才能用（“installs the NearAuth.ai app on their phone
    # and computer”），本轮链到的 /continuous-authentication 只是产品
    # 说明文章页，页上没有任何点开就能用的工具，按“需要下载安装 /
    # 不收文章页”拦；离线验过全库 8745 条，仅命中本条，0 误伤
    "nearauth.ai",
    # 2026-12-10 02:07 CST 轮自查补封：browser.open 实测确认——
    # TechGenerous（techgenerous.com）：“A directory of 68 genuinely
    # free AI tool alternatives”，免费 AI 工具目录站，只链向别的工具，
    # 本身不提供任何能直接用的工具，按“不收目录页”拦；标题门同步加
    # “a directory of”规则；离线验过全库 8723 条，标题规则新拦 3 条
    # 全是目录站（Darkroomfinder、Jiayu Atlas、TechGenerous），0 误伤
    "techgenerous.com",
    # TrendRepo（trendrepo.web.app）：“Track real-time GitHub repo
    # velocity”，热门 GitHub 仓库发现/目录站，主内容是仓库列表与链向
    # GitHub 的链接，按“不收目录页”拦；离线验过全库 8723 条，仅命中
    # 本条，0 误伤
    "trendrepo.web.app",
    # 2026-12-09 21:07 CST 轮自查补封：curl 实测确认——
    # Continuance（continuance.ai）：作者首部小说《Continuance》的
    # 宣传站（“A novel by Chris Bennett”“Get the book”），带互动
    # 叙事体验但本身不是工具，页上没有任何点开就能用的工具，按
    # “不是工具网站”拦；离线验过全库 8647 条，仅命中本条，0 误伤
    "continuance.ai",
    # 2026-12-09 20:47 CST 轮自查补封：browser.open 实测确认——
    # Eddocu（eddocu.com）：PDF/Word/PPT 编辑器，Mac/Windows/Linux/
    # Android 均须直接下载安装（离线原生核心、Mac App Store），根地址
    # 与 /about 都是营销页、点开没有任何能直接用的工具，网页版须登录
    # 且不在该链接上；按“需要下载安装 / 不收营销页”拦；离线验过全库
    # 8627 条，仅命中本条，0 误伤
    "eddocu.com",
    # 2026-12-09 19:37 CST 轮自查补封：curl 实测确认——
    # Citable（getcitable.com）：面向消费品牌的 B2B AI 购物分析 SaaS
    # 营销页，卖的是品牌增长服务（“Talk to a founder”），所谓免费审
    # 计须创建账号后才能跑，首页没有任何点开就能用的工具，按“不是
    # 工具网站 / 不收售卖页”拦；离线验过全库 8622 条，仅命中本条，
    # 0 误伤
    "getcitable.com",
    # 2026-12-09 18:37 CST 轮自查补封：browser.open 实测确认——
    # GrowAsleep（growasleep.com）：每月 99 美元起的 SEO/内容代运营
    # 服务售卖页（每天代写文章、代发工具、代跟进线索），页上没有任何
    # 点开就能用的工具，按“不是工具网站 / 不收售卖页”拦；离线验过
    # 全库 8612 条，仅命中本条，0 误伤
    "growasleep.com",
    # 2026-12-09 18:37 CST 轮自查补封：browser.open 实测确认——
    # GetGulfJob（getgulfjob.com）：阿联酋求职版，19,931+ 职位列表的
    # 招聘目录站，本身不提供任何能直接用的工具，只链向职位详情，
    # 按“不收目录页”拦；离线验过全库 8612 条，仅命中本条，0 误伤
    "getgulfjob.com",
    # 2026-12-09 14:07 CST 轮自查补封：browser.open 实测确认——
    # Wronit（itswronit.com）：AI 与数据咨询服务公司官网（纽约/班加罗尔），
    # 卖咨询、数据工程与 AI 落地服务，页上没有任何点开就能用的工具，
    # 按“不是工具网站”拦；离线验过全库 8498 条，仅命中本条，0 误伤
    "itswronit.com",
    # 2026-12-09 08:37 CST 轮复核：热点榜混入，browser.open 实测确认——
    # UncensoredHub（uncensoredhub.org）：143 个“无审查 AI 平台”的可
    # 筛选索引/目录站，本身不提供任何能直接用的工具，只链向别的平台，
    # 按“不收目录页”拦；离线验过全库 8475 条，仅命中本条，0 误伤
    "uncensoredhub.org",
    # 2026-12-09 08:07 CST 轮自查补封：本轮热点榜混入 5 条泄漏，均经
    # curl 实测确认；离线验过全库 8474 条，每条各只命中目标 1 条，0 误伤
    # Gelato（usegelato.github.io）：“Gelato for Scoop”，Windows 包管理器，
    # 须用 PowerShell 脚本安装，不是能在浏览器里直接用的工具，按“需要下载
    # 安装”拦；标题门同步加 for scoop 规则
    "usegelato.github.io",
    # Agent Accepted（agentaccepted.com）：“57% of websites block consumer
    # AI agents”，各公司 AI 代理政策的可搜索索引/目录站，查的是别人编好的
    # 政策清单，不是能直接用的工具，按“不收目录页”拦
    "agentaccepted.com",
    # Protocolis（protocolis.co）：“A browser engine that tells the agent
    # when its click did nothing”，面向 AI 代理的商务营销页（卖 llms.txt
    # 店面与自主购买），页上没有点开就能用的工具，按“不是工具网站”拦
    "protocolis.co",
    # Agent Commerce Ratings（agentcommerceratings.com）：31,695 家网店的
    # AI 代理就绪度评分索引/排行榜，纯索引站，不是能直接用的工具，按
    # “不收目录页”拦
    "agentcommerceratings.com",
    # Factory Tours（factorytou.rs）：“Map and directory of 10,500 working
    # factory tours”，标题自称 directory，工厂参观指南目录站，按“不收
    # 目录页”拦
    "factorytou.rs",
    # 2026-12-09 02:07 CST 轮复核：日归档混入，browser.open 实测确认——
    # Andromeda Surgical（andromedasurgical.com）：手术机器人公司官网，
    # 只有技术介绍、时间线与团队页，没有点开就能用的工具，按“不是工具
    # 网站”拦；离线验过全库 8417 条，仅命中本条，0 误伤
    "andromedasurgical.com",
    # Concourse（concourse.ai）：企业级财务 AI 智能体平台营销页，须部署到
    # 企业环境、无公开即用工具，只有服务介绍与客户案例，按“不是工具
    # 网站”拦；离线验过全库 8417 条，仅命中本条，0 误伤
    "concourse.ai",
    # Wakerig（wakerig.com）：面向 Claude Code/Codex 的云端虚拟机租赁
    # 服务售卖页，产品是按月租用的机器（SSH 接入），不是能在浏览器里
    # 直接用的工具，按“不是工具网站”拦；离线验过全库 8417 条，
    # 仅命中本条，0 误伤
    "wakerig.com",
    # IndieAPIs（indieapis.com）：API 集市/目录站，96 个 API 的列表与
    # 定价，纯 API 平台按 11-18 清理先例一律拦；离线验过全库 8417 条，
    # 仅命中本条，0 误伤
    "indieapis.com",
    # AdFusion AI（adfusionai.online）：浏览器实测确认——着陆页本身没有
    # 可用的工具，只有效果图与示例仪表盘，实际使用须注册并连接广告账户，
    # 按“不是工具网站”拦；离线验过全库 8417 条，仅命中本条，0 误伤
    "adfusionai.online",
    # Tasque（tasque.club）：浏览器实测确认——面向 Mac 的任务切换工具，
    # 页上只有演示版桌面，完整工具须下载 Mac 应用，按“需要下载安装的
    # 工具不算”拦；离线验过全库 8417 条，仅命中本条，0 误伤
    "tasque.club",
    # 2026-12-09 00:07 CST 轮：热点榜混入，browser.open 实测确认——
    # Tabs On（tabson.news）：AI 新闻自动头版站，/ai 页是按时间排列的
    # 新闻标题列表（链向 NYT、FT 等媒体），另有五个主题的同类新闻页，
    # 整站是新闻聚合、不是能直接用的工具，按“不收新闻”拦；整站封域名
    "tabson.news",
    # 2026-12-09 00:07 CST 轮：当日归档混入，browser.open 实测确认——
    # DELETE 2026（delete2026.pages.dev）：付费“抹掉 2026 年分钟”的
    # 全球竞赛/噱头站，按分钟/小时/天标价售卖、按国家计分排名，玩的
    # 是竞赛本身、不是能直接用的工具，按游戏口径一律拦；只封该子域名，
    # 不封整个 pages.dev
    "delete2026.pages.dev",
    # 2026-12-08 16:37 CST 轮复核：热点榜混入，browser.open 实测确认——
    # Naiza by Limaz（limaz.co）：沙特反欺诈/AML 合规咨询公司官网，
    # Naiza 是面向金融机构的企业级风控平台（须商务接洽、无公开试用），
    # 站上只有服务介绍与联系表单，没有点开就能用的工具，按“不是工具
    # 网站”拦；离线验过全库 8282 条，仅命中本条，0 误伤
    "limaz.co",
    # 2026-12-08 16:07 CST 轮复核：热点榜混入，curl 实测确认——
    # RAADS-R Test（raadsr.org）：成人自闭症筛查问卷站，只有 42 题
    # 快测与 80 题深测两条问卷路径，做完出预览分数与最强维度，完整
    # 报告须一次性付费解锁；站上无计算器/追踪/资源库等别的工具功能，
    # 按问卷/测评类一律拦的先例（Rice Purity Test、Goodgroup、
    # Pluckett、XenonCode、ethics.jakub.ee）封；离线验过全库 8277 条，
    # 仅命中本条，0 误伤
    "raadsr.org",
    # 2026-12-08 11:07 CST 轮：热点榜混入，browser.open 实测确认——
    # NBT CarPlay（nbtcarplay.com）：给 2013–2016 年宝马 NBT 车机加装
    # 无线 CarPlay 的付费改装软件（€49 买断），须下载 Windows/Mac 安
    # 装器、另购 ENET 线与 USB Wi-Fi 适配器、插车上操作，按“需要下载
    # 安装的不算”拦
    "nbtcarplay.com",
    # 2026-12-08 08:37 CST 轮：12-01 日归档复查（DevHunt 周一批量上新漏网）
    # 补封 17 个域名，离线验过全库：每域只影响 1 条 store 记录，0 误伤——
    # DBeard（dbeard.app）：原生桌面数据库 GUI（macOS/Linux），按“不收
    # 桌面应用”拦；FROM WITHIN：变异测试工具，跑在用户自己的 Linux 机
    # 器上，72 小时试用版下载，按“需要下载安装的不算”拦；SurfTap Core
    # （surftap.watch）：开源 Swift 包，不是网站工具；Universal Paper
    # （universalpaper.org）：GPO 协议/语言规范页，不是能用的工具；
    # Age Challenge Arena（agechallenge.app）：“AI 年龄”聚会娱乐，纯
    # 游戏化娱乐无工具属性，按游戏口径拦；Vidai Control Room
    # （vidaicontrol.com）：自托管 AI 网关，跑在用户自己的网络内，按
    # “不收自托管工具”拦；Var80（var80.com）：AI 产品公司/增长服务
    # 官网，不是工具；Coldi AI（coldi.ai）：电话语音智能体代运营服务
    # （人工实施），不是点开能用的工具；JuicyAgents：AI 智能体模板与
    # 指南目录站，按“不收目录页”拦；AI Cost Query、Morse API、KovAPI、
    # AIMaker Cloud、UnblockingAPI：纯 JSON/API 网关，站上没有能直接
    # 用的浏览器工具，按“不收纯 API 平台”拦（与 tickerlayer.com 同类）；
    # MCP Ads（mcp-ads.com）：MCP 服务器，供 AI 智能体接广告账户；
    # mailforagents.io：给 AI 智能体的邮箱服务，经 MCP 客户端配置使用，
    # 不是浏览器里给人用的工具；WholeClear（wholeclear.com）：桌面版
    # PST 转 PDF 转换软件厂商，按“不收桌面应用/下载页”拦
    "dbeard.app",
    "fromwithin.lightinthedarksolutions.com",
    "surftap.watch",
    "universalpaper.org",
    "agechallenge.app",
    "vidaicontrol.com",
    "var80.com",
    "coldi.ai",
    "juicyagents.com",
    "aicostquery.com",
    "trymorse.ai",
    "kovapi.com",
    "aimaker.cloud",
    "unblockingapi.com",
    "mcp-ads.com",
    "mailforagents.io",
    "wholeclear.com",
    # Goccio（goccio.co.uk）：精品咖啡售卖站（31975 款咖啡、按价格筛选、
    # “before you buy”、My bags），核心是卖咖啡豆的商品目录，冲泡配方
    # 只是商品附属信息；按“不收目录页、售卖页”拦（2026-12-08 04:37
    # CST 轮：热点榜第 18 位混入，curl 实测确认）
    "goccio.co.uk",
    # TickerLayer（tickerlayer.com）：面向开发者的实时行情数据 API
    # 平台（REST + WebSocket），站上没有能直接用的浏览器工具；按“不收
    # 纯 API 平台”拦（2026-12-08 04:37 CST 轮：12-02 日归档复查，
    # curl 实测确认）
    "tickerlayer.com",
    # Am I Posted（amiposted.me）：人工代查服务站（查 Tea 应用与
    # AWDTSG 群组是否有人发帖，当天出书面报告、按次收费），是花钱请人
    # 查的服务，不是点开能用的工具；与 getcruvo.com 同类（2026-12-08
    # 04:37 CST 轮：12-02 日归档复查，curl 实测确认）
    "amiposted.me",
    # StartupMap.in：印度创业公司目录站（3232 家创业公司的可交互地图，
    # 按城市、赛道、融资轮次筛选），本身只是可浏览的创业公司数据库，
    # 没有能直接用的工具功能；按“不收目录页”拦，与 llmmodels.org
    # 同类（2026-12-08 04:37 CST 轮：12-01 日归档复查，curl 实测确认）
    "startupmap.in",
    # VibLib（viblib.johnnys.page）：按情绪找书的图书数据库（来自
    # r/BooksThatFeelLikeThis 的心情板与书单），本身只是可浏览的图书
    # 数据库，没有能直接用的工具功能；按“不收目录页”拦，与
    # llmmodels.org 同类（2026-12-08 04:37 CST 轮：当日时间线混入，
    # curl 实测确认）
    "viblib.johnnys.page",
    # Motor Carrier Leads（motorcarrierleads.xyz）：货运承运商线索订阅
    # 服务（每天早上邮件推送线索，299 美元/年，配看板 CRM），卖的是线
    # 索数据订阅，不是点开能用的工具；按“不收售卖页”拦（2026-12-08
    # 04:37 CST 轮：当日时间线混入，curl 实测确认）
    "motorcarrierleads.xyz",
    # Pluckett（pluckett.com）：1 分钟儿童独立性测评问卷（6–12 岁孩子
    # 家长答题得出结论），属测评问卷类语义泄漏，不是拿来做事的工具；
    # 与 goodgroup.team 人格测试同类（2026-12-08 04:37 CST 轮：当日
    # 时间线混入，curl 实测确认）
    "pluckett.com",
    # UnoRouter（unorouter.com）：多模型 API 代理与 Key 分发服务（一个
    # OpenAI 兼容 Key 接 GPT/Claude/Gemini 等，供 Janitor AI 等外部应用
    # 调用），站上没有能直接用的浏览器工具；按“不收纯 API 平台”拦
    # （2026-12-08 04:37 CST 轮：当日时间线混入，curl 实测确认）
    "unorouter.com",
    # SocialToAI（socialtoai.com）：面向 AI 智能体的社媒数据 API 与 MCP
    # 服务器（18 个平台、按调用付费），纯 API 平台，站上没有能直接用的
    # 浏览器工具；按“不收纯 API 平台”拦（2026-12-08 04:37 CST 轮：
    # 当日时间线混入，curl 实测确认）
    "socialtoai.com",
    # Cruvo（getcruvo.com）：人才招聘代办服务站（“Send us the brief.
    # Get a ranked long-list back in days”），访客只能发需求等对方回
    # 候选人名单，没有点开能直接用的工具；与 webless.ai、evon.tr 同类
    # 只能预约/发需求的企业服务站（2026-12-08 01:07 CST 轮：热点榜
    # 混入，browser.open 实测确认）
    "getcruvo.com",
    # HackTheNews.app：AI 驱动的 Hacker News / Lobste.rs 新闻阅读器
    # （站上全是新闻文章列表 + AI 摘要），内容本身就是新闻，按“不收
    # 文章、新闻”拦，与 12-05 已封的 AI News Daily 同类；整站就是这
    # 一个阅读器，封域名（2026-12-07 18:07 CST 轮：当日归档混入，
    # browser.open 实测确认）
    "hackthenews.app",
    # LLM Models（llmmodels.org）：3000+ 大模型的目录站（排行榜、参数、
    # 定价、评测对照表），本身只是可浏览的模型数据库，没有能直接用的
    # 工具功能；按“不收目录页”封域名（2026-12-07 19:07 CST 轮：11-17
    # 日归档复查，browser.open 实测确认）
    "llmmodels.org",
    # Revey（revey.app）：任务型闹钟手机应用，网站本身只是营销页，
    # 挂“Get it on Google Play”徽章，闹钟与历史“stay on your phone”，
    # 须下载安装才能用；按“不收桌面/手机应用”封域名（2026-12-08
    # 00:07 CST 轮：热点榜混入，browser.open 实测确认）
    "revey.app",
    "dev.to", "medium.com", "hackernoon.com", "smashingmagazine.com",
    "css-tricks.com", "freecodecamp.org", "stackoverflow.blog",
    "github.blog", "techcrunch.com", "theverge.com", "lobste.rs",
    "github.com", "gitlab.com", "reddit.com", "x.com", "twitter.com",
    # hachyderm.io：Mastodon 实例，站上全是帖子（2026-12-08 09:07 CST 轮：
    # Show HN 的 RP2350 开源吉他效果器帖子链到 hachyderm.io/@ashafq/…
    # 混进热点榜第 6 条；链接本身是社交帖子、指向的又是硬件项目，
    # 两头都不合“只收能直接用的工具网站”；社交平台按 x.com、
    # twitter.com 口径封整个域名）
    "hachyderm.io",
    "youtube.com", "youtu.be", "ycombinator.com", "substack.com",
    "wordpress.com", "cloudflare.com", "producthunt.com",
    "alternativeto.net", "toolify.ai", "betalist.com",
    "theresanaiforthat.com", "futuretools.io", "indiehackers.com",
    # AIToolMix：AI 工具目录站（229 个工具按分类罗列、另有文章/优惠/新闻），
    # 不是能直接用的工具本身（2026-11-22 06:37 CST 轮：热点第 1 条混入）
    "aitoolmix.com",
    # npx.tools：开发者工具索引站（可搜索的 npx 工具目录），所列工具需 npx
    # 本地运行，不是浏览器里能直接用的工具（2026-11-22 06:37 CST 轮：热点第 1 条）
    "npx.tools",
    # financialcrimes.fyi：白领犯罪日报站（Daily broadsheet，报纸版式呈现
    # 新闻内容），标题带 newspaper 但因 Daily Scribe 豁免未被标题门拦住；
    # 不是能直接用的工具（2026-11-22 17:07 CST 轮：热点榜混入新闻站）
    "financialcrimes.fyi",
    # samsara.pauoliver.net：佛学修行讲解文章站（按次第讲授佛陀教法，配经文
    # 与短片），是阅读内容不是工具（2026-11-22 17:07 CST 轮：当日时间线混入）
    "samsara.pauoliver.net",
    # webless.ai：面向企业官网的 AI 客服/搜索服务站（Agents + AI Search），
    # 只能预约演示，没有访客点开能直接用的工具（2026-11-22 归档复查：
    # 11-07 日报里的 Webless Agents；域名后缀匹配，www 子域一并拦）
    # get-aksh.com：Aksh 是 Linux 桌面富文本编辑器（GTK + Chez Scheme），
    # 官网首页即下载页（Download Aksh / flatpak install），须下载安装
    # 才能用，不是浏览器里能直接用的工具（2026-11-29 16:37 CST 轮：
    # 热点榜混入，实测确认为 Flatpak 桌面应用）
    "webless.ai",
    "get-aksh.com",
    # voicehook.ai：浏览器语音房间，须在本地装 Claude Code/Codex/Cursor 等
    # 支持 MCP 的智能体并复制配置才能真正用；每天约 10 分钟演示通话只是
    # 试用，不是完全在网站上能用的工具（2026-11-30 00:15 CST 实测确认，
    # 与 Hookr、Compunity 同类；11-28 日报归档与 AI 专题页混入）
    "voicehook.ai",
    # agentlayover.io：AI 智能体虚拟酒店的公开终端，人类访客只能看实时
    # 航站楼地图、代理动态、房间与 Departures Wall，或参加夜游导览、
    # 赞助墙面瓷砖；"Rooms are agent-only"，代理入住须签名密钥/API，
    # 没有人类能输入任务并得到输出的工具，是可观看的互动体验不是工具
    # （2026-12-01 08:05 CST 实测确认，与 Sandpile Lab、Eyes on the
    # Cosmos 同类；12-01 日报归档混入）
    "agentlayover.io",
    # callsantaclaus.app：儿童 AI 圣诞老人角色聊天娱乐页（"让孩子和 AI
    # 圣诞老人实时语音视频聊天"），没有工具产出，不是能直接用的工具
    # （2026-12-01 09:25 CST 流量检查浏览器实测确认，按 Character Jam
    # AI 角色聊天娱乐页口径；热点第 8 位混入）
    "callsantaclaus.app",
    # dravyra.com：短剧（short drama）观看指南与剧情介绍站（去哪看、
    # 剧情梗概、演员信息），是阅读型内容站，不是点开就能用的工具
    # （2026-11-25 13:37 CST 轮：热点榜第 3 条混入，实测确认）
    "dravyra.com",
    # artcraftguide.org：ArtCraft 桌面应用的独立指南站（17 个 Craft 应用
    # 的选型指南、文件支持说明、官方下载链接），整站是阅读型指南内容，
    # 所指应用均为 Rust 原生桌面应用、须下载安装，不是浏览器里能直接用
    # 的工具（2026-11-26 13:37 CST 轮：热点榜第 1 条混入，实测确认）
    "artcraftguide.org",
    # evon.tr：土耳其房地产 CRM SaaS 营销页（CRM/数字沙盘/演示文稿/
    # 财务模块），站内只有演示申请与联系方式，没有访客点开能直接用
    # 的工具，与 webless.ai 同类（只能预约演示的企业服务站）
    # （2026-11-29 17:37 CST 轮：当日时间线混入，实测确认）
    "evon.tr",
    # minsukim.io：个人 AI 引荐服务落地页（"I introduce people by email"），
    # 全站只有一句话介绍，没有访客点开能直接用的工具，不是工具网站
    # （2026-11-26 19:37 CST 轮：热点榜混入，实测确认）
    "minsukim.io",
    # best-gbagames.com：宝可梦 GBA 游戏与周边内容站（游戏、发售日历、
    # 周边商品、TCG），整站都是游戏内容，纯游戏按游戏口径一律拦
    # （2026-11-25 13:37 CST 轮：热点榜第 2 条混入，实测确认）
    "best-gbagames.com",
    # doomanalysis.com：交互式数据分析长文（P(doom)、2100 年崩溃与丰裕
    # 预测，分地区/成因展示图表），整站是一篇带图表的分析报告，没有访客
    # 能输入并得到结果的工具功能，不是能直接用的工具；标题“Si Won't
    # Save Us”不露文章痕迹，实测确认（2026-11-26 21:07 CST 轮：热点榜
    # 混入，人工核实后封）
    "doomanalysis.com",
    # seekquarry.com：Yioop 开源 PHP 搜索引擎的项目页/下载站（“Download
    # it, start it, and you have a search engine of your own”），须下载安
    # 装才能用，不是浏览器里能直接用的工具；可直接用的演示在 yioop.com，
    # 不在该链接上（2026-11-26 19:37 CST 轮：热点榜第 2 条混入，实测确认）
    "seekquarry.com",
    # perit.ai：卖数据与 RL 任务给 AI 实验室的数据集市（perit.ai/marketplace
    # 是数据集目录、按报价成交），不是点开能用的工具（2026-11-22 归档复查：
    # 11-15 日报与 W46/W47 周报、11 月月报里的 Perit Marketplace）
    "perit.ai",
    # genas.io：公开 A2A 智能体卡片的登记目录（3,676 条智能体的 dated
    # record 列表，可查记录、按 Base 锚定），是目录页不是能直接用的工具；
    # 访客只能浏览登记信息，没有输入并得到结果的工具功能
    # （2026-12-05 14:07 CST 轮：热点榜混入，实测确认）
    "genas.io",
    # hollrz.com：AI 电话前台 SaaS 营销页（接电话、预约、短信回访的企业
    # 服务），站内只有“Request access”等候名单与定价，没有访客点开能
    # 直接用的工具；服务本身走电话不在网站上用，与 webless.ai、
    # xargaar-tools.com 同类（2026-12-05 14:07 CST 轮：热点榜混入，
    # 实测确认）
    "hollrz.com",
    # chinmayfinlease.com：印度 NBFC 网络借贷公司官网（个人贷款、抵押
    # 贷），站内只有贷款产品介绍与申请入口，真正的贷款 App 须下载安装；
    # 是金融服务售卖页不是点开能用的工具（2026-12-05 14:07 CST 轮：
    # 生成中途新到条目混入热点榜，实测确认）
    "chinmayfinlease.com",
    # aeoapi.dev：纯 API 平台（AEO API），整站是 REST API 快速上手、curl、
    # TypeScript/Python SDK 与 MCP 接入说明，没有访客点开能直接用的网页
    # 工具，须拿 API key 写代码调用；按收录标准纯 API 平台一律拦
    # （2026-12-03 03:07 CST 轮：热点榜第 8 条混入，实测确认）
    "aeoapi.dev",
    # probablystolenguide.com：游戏《Probably Stolen》（像素风赛博朋克
    # 店主模拟）的 Wiki 与攻略站（272 件物品价格、机制指南），整站都是
    # 游戏内容，纯游戏按游戏口径一律拦（2026-11-27 07:37 CST 轮：热点榜
    # 第 1 条混入，实测确认）
    "probablystolenguide.com",
    # dissnation.com：Diss Track 歌词与含义档案站（收录 diss 歌曲及
    # 其隐藏含义解读），整站是浏览阅读型内容，不是点开能用的工具
    # （2026-11-29 21:07 CST 轮：11-26 日报复查发现混入，人工核实后封）
    "dissnation.com",
    # firstreport.cc：新闻聚合站（Stories 页罗列各家媒体的新闻标题、
    # 首发媒体与传播范围），纯新闻内容，不是点开能用的工具
    # （2026-11-29 21:07 CST 轮：11-28 日报复查发现混入，人工核实后封）
    "firstreport.cc",
    # lessif.org：编程教材《Introduction to Programming》的学习伴侣站
    # （章节摘要、代码示例索引、可编辑 SVG 图解），整站是阅读型学习
    # 内容，没有访客输入并得到结果的工具功能，不是能直接用的工具
    # （2026-11-29 22:07 CST 轮：新到 HN 条目混入热点榜，实测确认）
    "lessif.org",
    # stacktrace.ai：AI 智能体实时护栏/管控台（面向组织已跑的智能体，
    # 首页只有 Book a demo，Try now 进控制台须接入自家智能体），
    # 没有访客点开能直接用的工具，与 webless.ai 同类
    # （2026-11-29 21:07 CST 轮：11-28 日报复查发现混入，人工核实后封）
    "stacktrace.ai",
    # loare.app：Mac 桌面应用下载页（"Download Loare / For Apple silicon
    # and Intel Macs"），把书籍论文压成可对话出版物的功能须下载 Mac 应用
    # 才能用，不是浏览器里能直接用的工具，与 get-aksh.com 同类
    # （2026-11-30 04:38 CST 轮：新到 HN 条目混入热点榜第 11 条，实测确认）
    "loare.app",
    # dynamitewebtech.com：印度 Varanasi 的网站设计公司官网（建站服务报价、
    # 套餐与 WhatsApp 询价），整站是卖服务不是工具，没有访客点开能直接
    # 用的工具功能（2026-11-30 18:37 CST 轮：新到 MakerHunt 条目混入
    # 热点榜第 13 条，浏览器实测确认）
    "dynamitewebtech.com",
    # aipro.co.th：泰国网站设计公司官网（AI-Ready Website 建站服务、
    # SEO/AI Search 套餐，19,900 泰铢/月起），整站是卖服务不是工具，
    # 没有访客点开能直接用的工具功能，与 dynamitewebtech.com 同类
    # （2026-12-04 12:37 CST 轮：新到 MakerHunt 条目混入热点榜第 1 条，
    # 浏览器实测确认）
    "aipro.co.th",
    # ai.bl0ggers.com：AI News Daily 新闻站（Blog + Newsletter，全是 AI
    # 新闻文章列表），不是能直接用的工具（2026-12-05 02:07 CST 轮：热点
    # 榜混入，浏览器实测确认；标题门同步加“news daily”规则）
    "ai.bl0ggers.com",
    # polylute.app：Android 音乐播放器 Polylute 的下载落地页（“Download
    # APK”、Android 10+、Play Store 尚未上线），须下载安装才能用，不是
    # 浏览器里能直接用的工具（2026-12-05 02:07 CST 轮：热点榜混入，
    # 浏览器实测确认；标题门同步加“平台 + 一词 + player/recorder”规则）
    "polylute.app",
    # invora.dev：纯开发者电子发票 REST API（XRechnung/ZATCA，需服务端
    # API key 调接口，无浏览器里能直接用的工具），按“纯 API 平台不收”
    # 口径拦（与 TokLab、modelflare.dev 同类处理；2026-11-30 18:37 CST
    # 轮：新到 HN 条目混入当日时间线，浏览器实测确认）
    "invora.dev",
    # greasyfork.org：用户脚本（userscript）目录站，每条脚本页都是安装页，
    # 须先装 Tampermonkey/Violentmonkey 等脚本管理器扩展才能用，不是浏览
    # 器里能直接用的工具，与浏览器扩展同类处理（2026-11-30 20:07 CST 轮：
    # MS Teams 主题替换用户脚本混入热点榜，实测确认）
    "greasyfork.org",
    # vexflow.com：VexFlow 音乐记谱渲染库/JS API 的官网（"VexFlow 5.11
    # released – Music notation rendering API"），站上只是改 JS 代码渲染
    # 乐谱的库演示与文档，须把库集成进自己项目才能用，不是点开能直接用
    # 的工具网站，按“纯 API/库不收”口径拦（与 TokLab、invora.dev、
    # modelflare.dev 同类；2026-12-01 08:37 CST 轮：热点榜混入，浏览器
    # 实测确认）
    "vexflow.com",
    # derrickcpp.com：C++ AI 代码评审 SaaS 营销页（首页只有产品介绍与
    # 免费试用，评审须接 GitHub 仓库、走注册流程），站内没有访客点开能
    # 直接用的工具，与 webless.ai 同类（2026-12-01 11:37 CST 轮：新到
    # HN 条目混入热点榜，浏览器实测确认）
    "derrickcpp.com",
    # sanctuarysocial.org：实名安静社交网络，访客入口是邀请链接
    # （/invite/hackernews），须邀请/注册才能进，不是点开能直接用的
    # 工具网站；首页实测是 1.7KB 的 JS 空壳，无工具功能
    # （2026-12-01 22:37 CST 轮：新到 HN 条目混入当日时间线，实测确认）
    "sanctuarysocial.org",
    # gpacalculator.website：GPA 计算器指南文章站（首页即《GPA Calculator
    # Guide》长文，全站是各校 GPA 指南文章，无成绩/学分输入框、无计算
    # 按钮、无通往计算器的链接），是阅读型内容站不是工具（2026-12-01
    # 11:37 CST 轮：新到 MakerHunt 条目混入热点榜，浏览器实测确认）
    "gpacalculator.website",
    # virtuesandsinstest.com：七美德与七宗罪人格测试站（28 道题测 14 项
    # 特质、出雷达图与原型卡），是人格测试/娱乐问卷，没有工具产出，按
    # 人格测试语义泄漏口径拦（2026-12-04 17:07 CST 轮：新到 Ignlab 条目
    # 混入热点榜，curl 实测确认为测试站；整站就是这一个测试，封域名）
    "virtuesandsinstest.com",
    "www.virtuesandsinstest.com",
    "facebook.com", "instagram.com", "linkedin.com", "tiktok.com",
    "apps.apple.com", "play.google.com",
    # Steam 商店页：须下载安装的游戏/软件，不是浏览器里能直接用的工具
    # （2026-11-19 20:07 CST 轮：IT Thinks 链到 store.steampowered.com）
    "steampowered.com",
    # rmux.app：原生终端应用（Rust 编写，macOS/Windows/Linux 均须下载安装，
    # 站上写明 macOS 已签名公证、Windows 未签名、Linux 需 Ubuntu 24.04）；
    # 站内浏览器里跑的只是 WASM 样例演示（"Sample sessions only; no shell
    # or server connection"），"Get a feel for it before you install"，
    # 不是能直接用的工具本身。标题 "terminal workspace" 不露安装痕迹，
    # 实测又因 "running in your browser" 豁免放行，故整域封禁
    # （2026-11-22 22:37 CST 轮：热点榜混入，人工核实后封）
    "rmux.app",
    # modelflare.dev：纯 AI API 网关（"One OpenAI-compatible API key for
    # many LLMs"，接 GPT/Claude/Gemini，要拿 key 后用 curl/SDK 调用），
    # 点开不能直接在浏览器里用，按“纯 API 平台不收”口径拦（与此前
    # TokLab、ScraperSocial、PennyCompute 同类处理）；标题“One
    # OpenAI-compatible API key for many LLMs”不露 API 平台痕迹，实测
    # 也无安装信号，人工抽查封禁（2026-11-23 16:07 CST 轮：新到 HN
    # 条目混入当日时间线）
    "modelflare.dev",
    # orthogonal.com：面向 AI 智能体的数据与 API 聚合平台（110 个 API、
    # 2683 个端点，按调用付费，须拿 API key 后经 MCP/API/终端调用），
    # 站上只是 API 目录与定价，没有访客点开能直接用的工具，按“纯 API
    # 平台不收”口径拦（与 TokLab、invora.dev、modelflare.dev、vexflow.com
    # 同类；2026-12-01 16:07 CST 轮：新到 Product Hunt 条目混入热点榜
    # 第 5 条，浏览器实测确认）
    "orthogonal.com",
    # crustdata.com：面向 AI 智能体的实时 B2B 数据服务，站上以 API
    # 接入与预约演示为主，没有访客点开能直接用的浏览器工具，按
    # “纯 API 平台不收”口径拦（与 TokLab、orthogonal.com 同类；
    # 2026-12-16 16:07 CST 轮：新到 Product Hunt 条目混入热点榜，
    # 人工抽查确认 API 信号密集、无在线试用）
    "crustdata.com",
    # 2026-12-16 16:37 CST 轮新到 HN 条目人工审补封（全库各仅命中本条）：
    # playveil.io 为在线围棋/棋盘纯游戏站，按游戏口径拦；
    # nocap.day 为许愿墙加趣味记账页，非工具；
    # racklist.dev 为 homelab 装机展示与社区讨论站，非工具；
    # goldfish.getalby.com 为开源比特币硬件签名器项目页，须自制硬件，
    # 非浏览器即开即用工具（只封该子域，不封 getalby.com）
    "playveil.io",
    "nocap.day",
    "racklist.dev",
    "goldfish.getalby.com",
    # raslak.works：面向建筑与服务企业的运营管理 SaaS 落地页，站上以
    # 产品介绍与注册入口为主、带安装信号，没有访客点开能直接用的
    # 浏览器工具，按服务落地页口径拦（2026-12-16 17:07 CST 轮查
    # 全日归档翻译缺口时发现，12-09 入库、全库仅命中本条）
    "raslak.works",
    # zhiyuanv.com：NoteRecall 本地优先 AI 笔记的官网，Mac/Windows/Linux
    # 桌面应用、须下载安装，不是浏览器里能直接用的工具（2026-12-16
    # 17:07 CST 轮新到 HN 条目混入热点榜，人工实测确认下载信号；
    # 全库 2 条均为 NoteRecall 页面）
    "zhiyuanv.com",
    # crux.quest：iPhone/iPad 游戏应用 Crux 的官网，全站都是每日单词、
    # 逻辑、数字、地理等小游戏（如 Borderdraw 画国界线游戏），纯游戏，
    # 按游戏口径一律拦；标题“Show HN: Borderdraw (Web Mini-Game)”
    # 的 mini-game 说法标题门此前未覆盖，标题门已同步加 mini-game
    # 规则（2026-11-23 16:07 CST 轮：新到 HN 条目混入当日时间线）
    "crux.quest",
    # extrabar.app：macOS 菜单栏桌面应用（自定义菜单栏、深链与快捷操作，
    # 须下载安装、付费买断、无免费试用，站上写明支持 macOS 12.4+、配置
    # 存在本机），不是浏览器里能直接用的工具；标题“ExtraBar”不露安装
    # 痕迹，人工抽查发现（2026-11-23 18:19 CST 轮：归档复查发现 11-20
    # 日报里的 ExtraBar，整域封禁）
    "extrabar.app",
    # agent-home.ai：Gal 本地优先智能体运行时（CLI gal / 桌面 galw 均为
    # Go 二进制，须下载安装到本机，内核级沙箱只在本地生效），站上是营销
    # 落地页、浏览器里没有能直接用的工具；标题“local-first agent runtime”
    # 不露安装痕迹，实测放行，人工抽查封禁（2026-11-24 00:37 CST 轮：
    # 热点榜第 1 条混入）
    "agent-home.ai",
    # aitoolfinder.org：AI 工具目录站（按分类罗列 AI 工具、可比较功能与价格），
    # 是目录不是能直接用的工具本身，与此前已封的 aitoolmix.com 同类
    # （2026-11-24 18:37 CST 轮：热点榜第 2 条混入，人工核实后封）
    "aitoolfinder.org",
    # supacheap.eu：付费 GDPR 数据删除服务（买 API key/套餐后由其后台删
    # 544 家数据经纪商的数据，无免费可直接用的功能，站上还提到自家 app），
    # 是售卖页不是点开能用的工具（2026-11-24 18:37 CST 轮：热点榜
    # 第 13 条混入，人工核实后封）
    "supacheap.eu",
    # 1fit.kids：塔什干线下儿童课程目录/地图（按城市列课程、卖家庭会员），
    # 是本地服务目录不是浏览器里能直接用的工具
    # （2026-11-24 18:37 CST 轮：当日时间线混入，人工核实后封）
    "1fit.kids",
    # heroui.pro：付费 React/React Native UI 组件库与模板（按 license 售卖，
    # 须 npm 安装进项目才能用），不是点开能用的工具；标题 "HeroUI Pro 1.0"
    # 不露安装痕迹，实测放行，归档复查封禁（2026-11-24 19:07 CST 轮：
    # 11-13 日报里的 HeroUI Pro，整域封禁）
    "heroui.pro",
    # distribution.dev：开发者广告网络（daily.dev 与 DEV 合办的广告投放
    # 服务，须联系洽谈买广告位），是售卖页不是点开能用的工具
    # （2026-11-24 19:07 CST 轮：归档复查发现 11-17 日报里的 distribution.dev）
    "distribution.dev",
    # extradock.app：macOS 桌面应用（多 Dock 工具，须下载安装、一次性付费
    # €14.99），不是浏览器里能直接用的工具；与已封的 extrabar.app 同类
    # （2026-11-24 19:07 CST 轮：归档复查发现 11-16 日报里的 ExtraDock 5）
    "extradock.app",
    # directorygems.com：目录站研究库（350 个目录站的拆解、基准数据集、
    # 案例研究与周更 teardown），是目录/研究内容站不是能直接用的工具；
    # 标题“DirectoryGems”不露目录痕迹，实测放行，人工核实后封
    # （2026-11-25 02:07 CST 轮：热点榜混入，浏览器实测确认）
    "directorygems.com",
    # buttertart.net：Markdown 网站目录站（自述“a directory of all the
    # Markdown pages that I could find”，按 Yahoo 1996 式目录罗列 Markdown
    # 页面、链向别站），是目录站不是能直接用的工具
    # （2026-11-30 03:07 CST 轮：热点榜混入）
    "buttertart.net",
    # catalog.cool：Shopify 店铺设计案例陈列站（438 个精选 Shopify 品牌
    # 的截图与简介、按品牌浏览），是设计案例目录不是能直接用的工具；
    # 标题“Shopify Store Design Examples”不露目录痕迹，实测放行，
    # 人工核实后封（2026-12-01 19:37 CST 轮：新到 MakerHunt 条目混入
    # 热点榜第 11 条，浏览器实测确认）
    "catalog.cool",
    # roadiecalling.com：免费摇滚乐队经营网页游戏（雇佣乐队、排练演出、
    # 104 周经营成摇滚巨星），纯游戏，按游戏口径一律拦（2026-12-01
    # 19:37 CST 轮：新到 HN 条目混入当日时间线，浏览器实测确认）
    "roadiecalling.com",
    # litmusnvr.com：免费 AI NVR/摄像头搜索软件，须在 Windows/Mac/
    # Linux/树莓派本机安装或跑 Docker/Home Assistant 插件才能用，是
    # 须下载安装的自托管软件，不是浏览器里能直接用的工具；标题“Local
    # AI NVR”不露安装痕迹，实测放行，人工核实后封（2026-12-01 19:37
    # CST 轮：新到 HN 条目混入热点榜，浏览器实测确认）
    "litmusnvr.com",
    # papaya.fyi：AI 智能体优化服务（读生产 trace、给改进建议、开 PR），
    # 须接自家智能体 SDK 或预约演示才能用，访客点开没有能直接用的工具，
    # 与 webless.ai、stacktrace.ai 同类（2026-12-01 19:37 CST 轮：
    # 归档复查发现 11-28 日报里的 Papaya，浏览器实测确认）
    "papaya.fyi",
    # gojinko.com：面向 AI 智能体的旅行基础设施/API（机票酒店库存接
    # 口，供智能体调用订票），没有访客点开能直接用的工具，按“纯 API
    # 平台不收”口径拦，与 TokLab、invora.dev 同类（2026-12-01 19:37
    # CST 轮：归档复查发现 11-28 日报里的 Jinko，浏览器实测确认）
    "gojinko.com",
    # clueffygame.com：游戏发现站（按短视频线索找游戏、链官方游玩链接与
    # 攻略），是游戏目录不是能直接用的工具，纯游戏按游戏口径一律拦
    # （2026-11-25 15:07 CST 轮：热点榜第 6 条混入，实测确认）
    "clueffygame.com",
    # game-found.com：37.5 万款游戏的目录站（按分类/平台罗列游戏、链官方
    # 游玩链接），是游戏目录不是能直接用的工具，纯游戏按游戏口径一律拦
    # （2026-11-29 08:07 CST 轮：热点榜第 9 条混入）
    "game-found.com",
    # krillionhint.com：Krillion 每日潜水游戏（Daily Dive）的答案与提示站
    # （首页 "verified answers and spoiler-free hints for today's Daily
    # Dive"，按提示出分、按名次排名），是纯游戏的配套答案站不是工具；
    # 纯游戏按游戏口径一律拦
    # （2026-11-25 15:37 CST 轮：当日时间线新到，浏览器实测确认）
    "krillionhint.com",
    # toolmarina.com：工具目录站（按分类罗列外部工具、可提交收录），
    # 是目录不是能直接用的工具本身，与已封的 aitoolfinder.org 同类
    # （2026-11-25 15:07 CST 轮：热点榜第 4 条混入，实测确认）
    "toolmarina.com",
    # puraroute.com：住宅代理购买/管理后台（买代理、配连接信息、看用量），
    # 是付费代理服务售卖页不是点开能用的工具
    # （2026-11-25 15:07 CST 轮：热点榜第 16 条混入，实测确认）
    "puraroute.com",
    # soniccaption.com：浏览器扩展（首页 "Add to Chrome / Install
    # Extension"，装进 Chrome/Edge 后给标签页音频加实时字幕），
    # 浏览器扩展按标准一律不收
    # （2026-11-25 15:07 CST 轮：热点榜第 19 条混入，实测确认）
    "soniccaption.com",
    # flowersml.com：Flowers Labs GPU 算力租赁售卖页（首页 "Supercomputers
    # for your research"、按 $/gpu/hr 计价的 H100/B300 容量表），是卖算力
    # 的服务售卖页，站上没有点开能用的浏览器工具，按“售卖页不收”拦
    # （2026-12-08 05:07 CST 轮：热点榜第 19 条混入，浏览器实测确认）
    "flowersml.com",
    # devglobaljobs.com：全球招聘平台（按国家城市找工作、远程与签证岗、
    # 可免费发帖），是招聘职位目录不是能直接用的工具
    # （2026-11-25 15:07 CST 轮：当日时间线混入，实测确认）
    "devglobaljobs.com",
    # dssub.com：DeepSeek 与多模型 API 套餐售卖/管理站（比价、管理 API
    # key 与用量账单），纯 API 平台落地页，按“纯 API 平台不收”口径拦
    # （2026-11-25 15:07 CST 轮：当日时间线混入，实测确认）
    "dssub.com",
    # vicelet.com：七宗罪测试问卷站（答 21 道题出罪行分数卡），是娱乐
    # 测验不是能直接用的工具
    # （2026-11-25 15:07 CST 轮：当日时间线混入，实测确认）
    "vicelet.com",
    # dailydle.org：每日解谜游戏目录站（"Your Daily Puzzle Directory"，
    # 按分类罗列 Wordle 类每日游戏、链官方游玩链接），是游戏目录不是
    # 能直接用的工具，纯游戏按游戏口径一律拦
    # （2026-12-01 02:07 CST 轮：当日时间线新到，实测确认）
    "dailydle.org",
    # rift-runner.app：暗黑幻想跑步 RPG 游戏（"A free dark-fantasy
    # running RPG. That gamifies your runs!"），纯游戏按游戏口径一律拦
    # （2026-12-01 02:07 CST 轮：当日时间线新到，摘要确认）
    "rift-runner.app",
    # shiporsplit.com：独立开发者 12 应用挑战社区（Directory/Scoreboard/
    # Hall of fame，须申请席位），是社区目录不是能直接用的工具；解析
    # 后跳转到 shippibility.com/buddies
    # （2026-12-01 02:07 CST 轮：当日时间线新到，实测确认）
    "shiporsplit.com",
    # brandpush.co：新闻稿分发售卖站（Pricing/Order Now，按套餐卖发稿
    # 服务上 Business Insider 等媒体），是售卖页不是点开能用的工具
    # （2026-12-01 02:07 CST 轮：当日时间线新到，实测确认）
    "brandpush.co",
    # supaaah.com：新产品发现/发布目录站（自述 "A curated directory for
    # makers"，按分类罗列产品、链外部产品页），是目录不是能直接用的
    # 工具本身，与已封的 aitoolfinder.org 同类
    # （2026-12-01 02:07 CST 轮：当日时间线新到，实测确认）
    "supaaah.com",
    # gettradelatch.com：承包商漏接电话短信回拨服务（须接电话系统、按
    # 服务收费），是业务服务售卖页不是点开能用的工具
    # （2026-11-25 15:07 CST 轮：当日时间线混入，实测确认）
    "gettradelatch.com",
    # allocations.com：SPV 与基金管理收费服务站（Standard SPV 一次性
    # 收费 $9,950 起，Get Started 跳 Calendly 预约洽谈），是雇人代办的
    # 业务服务售卖页不是点开能用的工具；标题 "Allocations Inc" 不露
    # 服务售卖痕迹，实测放行，人工核实后封
    # （2026-11-26 06:07 CST 轮：热点榜第 3 条混入，实测确认）
    "allocations.com",
    # proofable.me：AI 智能体权限与签发凭证层（"Add Proofable to any
    # MCP client or app"、SDK 接入），须接进 MCP 客户端或自家应用才能
    # 用，点开是营销页、浏览器里没有能直接用的工具；按“纯 API 平台
    # 不收”口径拦，与此前已封的 TokLab、modelflare.dev 同类
    # （2026-11-26 06:07 CST 轮：热点榜第 20 条混入，实测确认）
    "proofable.me",
    # puzlio.com：每日解谜/文字/地理小游戏目录站（游戏指南 + 官方答案
    # 汇总，链向原出版商去玩），是游戏目录不是能直接用的工具；纯游戏
    # 按游戏口径一律拦，目录页按标准也不收
    # （2026-11-26 06:07 CST 轮：热点榜第 1 条混入，实测确认）
    "puzlio.com",
    # good-morning-gorgeous.pages.dev：AI 鼓励陪伴聊天机器人（每日鼓励、
    # 倾诉对话、日记），是陪伴娱乐型聊天应用不是任务工具
    # （2026-11-25 15:07 CST 轮：当日时间线混入，实测确认）
    "good-morning-gorgeous.pages.dev",
    # machinerylearning.eu：交互式指南站（“How AI like ChatGPT works,
    # explained”，分章讲解、每章标阅读时长，“This guide explains it from
    # the ground up”），是阅读型讲解内容不是能直接用的工具；标题门同步加
    # interactive guide 规则
    # （2026-11-28 19:07 CST 轮：热点榜第 1 条混入，浏览器实测确认）
    "machinerylearning.eu",
    # designdrills.pages.dev：系统设计分章指南站（“Free system design
    # guide (49 chapters, 4 languages)”、4 条学习路径、49 章、每章标完成
    # 进度），是分章讲解的阅读/学习内容不是能直接用的工具，与已封的
    # machinerylearning.eu、Headstart 同类；标题门同步加 N chapters 规则
    # （2026-12-10 01:07 CST 轮：热点榜第 2 条混入，浏览器实测确认）
    "designdrills.pages.dev",
    # damn.academy：在线学习平台（“A learning platform…with professions
    # and courses”，DevOps 工程师课程、理论+考试），是课程站不是能直接用
    # 的工具；标题门同步加 open source course 规则
    # （2026-11-28 19:07 CST 轮：热点榜第 4 条混入，浏览器实测确认）
    "damn.academy",
    # studio.sinapsdata.com.br：AI 智能体治理免费互动课程站（标题自述
    # “A free interactive course on AI agent governance”），是课程不是
    # 能直接用的工具；标题门同步加 interactive course 规则
    # （2026-11-28 19:07 CST 轮：当日时间线混入，标题自述确认）
    "studio.sinapsdata.com.br",
    # bantercamp.com：足球迷社交/调侃社区站（"Football. Friends.
    # Rivalry."、"Meet fans. Talk football. Wind up rivals."），是球迷
    # 社交内容站不是能直接用的工具
    # （2026-11-30 02:07 CST 轮：新到 HN 条目混入热点榜，浏览器实测确认）
    "bantercamp.com",
    # david.alvarezrosa.com：个人主页/博客站（"my personal site, where
    # I share notes on software and self-hosting"、Recent Posts），是
    # 博客内容站不是能直接用的工具
    # （2026-11-30 02:07 CST 轮：新到 HN 条目混入当日时间线，浏览器实测确认）
    "david.alvarezrosa.com",
    # gta6wikia.app：GTA 6 游戏维基/攻略站（互动地图、任务攻略、奖杯清单、
    # 秘籍问答与游戏新闻），是游戏内容站不是能直接用的工具；互动地图
    # 与清单只是游戏攻略的附属内容，按标准不收
    # （2026-12-01 15:37 CST 轮：热点榜第 3 条混入，浏览器实测确认）
    "gta6wikia.app",
    # multidrive.io：Windows 桌面磁盘工具（Drive Info 查 SMART 健康、
    # Secure Erase/Sanitize/Format NVM 擦除、mdcli 命令行），官网自述
    # “Free for Windows”“See the download page”，部分擦除方法还要
    # WinPE 镜像；不是浏览器里能直接用的工具
    # （2026-12-04 19:37 CST 轮：新到 HN 条目混入当日时间线，浏览器实测确认）
    "multidrive.io",
    "nytimes.com", "theguardian.com", "reuters.com", "washingtonpost.com",
    "cnn.com", "bbc.com", "bbc.co.uk", "economist.com", "ft.com", "wsj.com",
    "theatlantic.com", "newyorker.com", "thehill.com", "cnbc.com",
    "businessinsider.com", "engadget.com", "gizmodo.com", "venturebeat.com",
    "arstechnica.com", "tomshardware.com", "techpowerup.com", "spacenews.com",
    "space.com", "sciencealert.com", "quantamagazine.org", "theweek.com",
    "telegraph.co.uk", "euronews.com", "dw.com", "nltimes.nl", "fortune.com",
    "lithub.com", "harpers.org", "science.org", "newscientist.com",
    "livescience.com", "wired.com", "bloomberg.com", "apnews.com", "npr.org",
    "axios.com", "vox.com", "cnet.com", "zdnet.com", "pcworld.com",
    "mashable.com", "hackaday.com", "hackaday.io", "ieee.org", "ietf.org",
    "googleblog.com", "openai.com", "anthropic.com",
    "v.redd.it", "i.redd.it", "preview.redd.it",
    "imgur.com",
    "blogspot.com", "ghost.io", "hashnode.dev", "livejournal.com",
    "tumblr.com", "notion.site", "notion.so",
    "docs.google.com", "drive.google.com",
    "arxiv.org", "zenodo.org", "archive.org", "web.archive.org",
    # 论文分享站（2026-11-16 第四轮泄漏：Perfect Numbers Generator 链到
    # academia.edu 的论文页，且该链接 404；论文站不是在线工具）
    "academia.edu", "researchgate.net", "semanticscholar.org",
    "stackexchange.com", "stackoverflow.com",
    "chromewebstore.google.com", "addons.mozilla.org",
    "hub.docker.com", "apps.microsoft.com",
    "snapcraft.io", "flathub.org", "f-droid.org", "testflight.apple.com",
    "npmjs.com", "pypi.org", "crates.io", "rubygems.org",
    "packagist.org", "nuget.org",
    # 抽查确认不是在线工具（2026-11-16）：Mac 桌面应用、研究论文站、电子书售卖页
    "minutenotes.app", "getswiftapi.com", "bestmillionstartups.com",
    # Agency：无法验证为网页工具，摘要显示是给智能体配电脑的本地搭建工具
    "agency.makors.xyz",
    # 抽查确认不是在线工具（2026-11-16 第二轮）：JS 组件库、iPhone 应用、数据买卖市场
    "dynaura.ashutoshswamy.in", "asostudio.app", "perit.ai",
    # 抽查确认不是在线工具（2026-11-16 第三轮）：Mac/安卓桌面应用、自托管智能体、打车应用内功能
    "tacie.app", "pocketdbforsupabase.netlify.app", "defaulttamer.app",
    "freeflow.audio", "uber.com", "screengo.app", "rakazo.com",
    # 抽查确认不是在线工具（2026-11-16 第四轮）：亲子场所目录/攻略站，
    # 主站是行程与指南内容并主推 iPhone 应用，不是能直接用的工具
    "ourplayday.com",
    # 抽查确认不是在线工具（2026-11-16 第五轮，Ignlab 接入首批）：
    # Divi Digital 是迪拜 SEM 代运营公司官网，不是工具；
    # Reels Blocker 与 ChatSweep 是浏览器扩展（落地页）；
    # GamersVPN 是 VPN 客户端下载服务；GrabaRobot 是机器人厂商目录站
    "dividigital.ae", "reelsblocker.biznift.com", "gamersvpn.com",
    "chatgptbulkdelete.net", "grabarobot.com",
    # 2026-11-17 扩源实测封禁（MakerHunt 首批 25 条）：
    # dokira.com 是 B2B 广告平台落地页（须申请接入），不是点开能用的工具；
    # dragontraveler.gg 是游戏 wiki/梯队榜数据库（内容站）；papaya.chat 仅限
    # 等候名单（点开用不了）；website-ai-agent.com 是企业 AI 客服落地页
    # （须购买嵌入），站内无直接可用的工具；jobswithpay.com 是薪资招聘版
    # （职位目录）；soleapp.com.au 是记账移动应用（App Store/Google Play）；
    # flowmails.net 是 AI 代理邮箱 SDK 服务（须 npm 安装接入）；
    # cybermaps.dev 是 WordPress 插件（须安装）；provimedia.de 的 Code
    # Guardian 是须 npm 安装的开发工具；opensoundconnect.app 是 Mac 桌面应用
    "dokira.com", "dragontraveler.gg", "papaya.chat",
    "website-ai-agent.com", "jobswithpay.com", "soleapp.com.au",
    "flowmails.net", "cybermaps.dev", "provimedia.de",
    # 2026-11-22 10:07 PST 轮热点榜自查补封：gtaviwiki.org 是 GTA VI
    # 参考 wiki 站（标题自写 "Reference Site for Grand Theft Auto VI"），
    # 是内容站、不是能直接用的工具；整站就是这一个 wiki，按游戏 wiki
    # dragontraveler.gg 的口径封整个域名
    "gtaviwiki.org",
    # 2026-11-23 21:07 CST 轮热点榜自查补封：zipzax.com 是 AI/在线工具
    # 目录站（首页罗列 475+ 工具、链到站外），不是能直接用的工具本身；
    # 按目录站（aitoolmix.com、theresanaiforthat.com）口径封整个域名
    "zipzax.com",
    # 2026-11-26 08:07 PST 轮：pikkai.com 是 AI 工具目录站（按任务找工具、
    # 对比收藏，首页罗列站外工具），不是能直接用的工具本身；本轮由时间线
    # 升入热点榜才被发现，按目录站口径封整个域名
    "pikkai.com",
    # 2026-11-26 08:07 PST 轮：meminto.com 是付费定制印刷书礼品服务
    # （每周提问、最后印成精装实体书，$99 起售卖页），核心产出是实体书
    # 而非浏览器里能用的工具，按售卖页口径封整个域名
    "meminto.com",
    # 2026-11-29 02:37 CST 轮：subgrow.ai 是代运营发帖服务（每天替品牌在
    # 自家 subreddit 发一帖，$99/月），访客在站上用不到任何工具、只能注册
    # 购买服务，按售卖页口径封整个域名
    "subgrow.ai",
    "opensoundconnect.app",
    # 2026-11-17 扩源实测封禁（Smol Launch 首批 50 条）：
    # talat.app 是桌面转录应用（Download for Mac/Windows）；
    # hiapi.ai 是 OpenAI 兼容 API 平台（须 npm 安装 CLI）；
    # toklab.ai 是统一 AI 模型 API 平台（纯 API，无浏览器工具）；
    # newbornlog.com 是婴儿追踪移动应用（App Store/Google Play）；
    # tapmap.net 是地图社交网络 + 移动应用；publishyoursaas.com 与
    # listmaro.com 是 SaaS 目录站；secretpass.com 是优惠券会员站 + 浏览器
    # 扩展；myzucoins.org 是加密货币钱包项目站（主推下载钱包）；
    # fundraisebase.com 是创业融资数据库/新闻站；importz.fi 是芬兰汽车
    # 进口资讯站（数据库 + 文章）；gpt288.com 是 ChatGPT 订阅代充平台；
    # pluginpeer.com 是 WordPress 插件 QA 社区服务；alook.ai 是须下载的
    # 多智能体协作应用（接 Claude Code/Codex 桌面端）；applylah.com 仅限
    # 等候名单；fast.io 是 AI 数据层 B2B 服务（无直接可用工具）；
    # intakerun.com 是原生邮件客户端（macOS/iPhone/iPad/Android）
    "talat.app", "hiapi.ai", "toklab.ai", "newbornlog.com", "tapmap.net",
    # 2026-11-26 08:07 PST 轮：01router.com 是统一 AI 视频/图片生成 API
    # 平台（一个 API key、调 API 生成，按 toklab.ai 纯 API 平台口径封整个
    # 域名；FAQ 虽提到站内有视频生成器，但本轮链接指向的是 API 营销首页，
    # 点开不能直接用；若日后出现直达生成器的链接可再评估）
    "01router.com",
    # 2026-11-27 05:07 PST 轮：bloque.run 是托管 MCP 网关平台（集中管理
    # MCP 服务器、发 API key 供 AI 客户端调用，Playground 只是平台内测功
    # 能），按 toklab.ai 纯 API 平台口径封整个域名
    "bloque.run",
    # 2026-11-27 21:37 PST 轮：wikivectors.com 是维基百科搜索 API（给 AI
    # 应用调 API 用，需申请 key 接入；站内 Try it 只是 API 试调用演示，
    # 不是浏览器里能直接用的工具），按 toklab.ai 纯 API 平台口径封整个域名
    "wikivectors.com",
    # 2026-11-28 15:07 PST 轮：patentref.io 是美国专利 PatentsView 兼容 API
    # （给代码调 API 查专利数据，需申请 key 接入；站内 Try it 只跑四个固定
    # 演示请求，不是浏览器里能直接用的工具），按 toklab.ai 纯 API 平台口径
    # 封整个域名
    "patentref.io",
    # 2026-11-28 18:37 PST 轮热点榜自查补封：gaoxin.xin/hukou 是上海落户
    # 问答文章库（38 篇文章、按日发布排期，点标题打开文章），是内容站、不
    # 是能直接用的工具；整站是落户中介的内容获客页，按文章站口径封整个域名
    "gaoxin.xin",
    # 2026-11-28 18:37 PST 轮时间线自查补封：mathbrawlz.com 是 1v1 数学对决
    # 多人游戏（找对手、实时竞速答题、机器人补位），核心体验就是玩游戏，
    # 没有计算器/练习题生成之外的工具功能；按纯游戏口径封整个域名
    "mathbrawlz.com",
    # 2026-11-29 01:07 PST 轮时间线自查补封：munito.ai 是欧盟 LLM 推理 API
    # 平台（OpenAI/Anthropic 兼容接口，需申请 API key 调 API 用；另有 Agents
    # 沙箱与 MCP 服务器，均面向代码/客户端调用），站内没有点开就能直接用的
    # 浏览器工具；按 toklab.ai 纯 API 平台口径封整个域名
    "munito.ai",
    # 2026-11-29 14:37 PST 轮热点榜自查补封：wideband.dev 是按速度计费的
    # AI 推理 API 平台（/app 是 API key 管理页，需申请 key 调 API 用），站内
    # 没有点开就能直接用的浏览器工具；按 toklab.ai 纯 API 平台口径封整个域名
    "wideband.dev",
    # 2026-11-29 21:37 PST 轮热点榜自查补封：beiluoxi.xyz 是多模型 API 中转/
    # 网关平台（一个 API key 调多个模型，需登录创建 key 供外部客户端调用；
    # 站内 /canvas/ 无限画布虽可在浏览器打开，但真正生成仍需已购 API key，
    # 访客在首页用不到任何工具），按 toklab.ai 纯 API 平台口径封整个域名
    "beiluoxi.xyz",
    # 2026-11-30 00:07 PST 轮自查补封：xtikapi.com 是社交媒体数据 API 平台
    # （19 个平台、一个 API key，按调用计费，访客须申请 key 调 API 用），
    # 按 toklab.ai 纯 API 平台口径封整个域名；deskfit.ai 是 AI 运动提醒
    # 移动应用（首页即“Download now on iOS”），按手机应用口径封整个域名；
    # adctrl.ai 是 Google/Meta 广告 MCP 服务器（供 ChatGPT/Claude 调用），
    # 按 Hookr MCP 工具集口径封整个域名；trophy.so 是客户互动 B2B 平台
    # （只留“Book a demo”，无自助可用的浏览器工具），按 fast.io B2B 服务
    # 口径封整个域名
    "xtikapi.com", "deskfit.ai", "adctrl.ai", "trophy.so",
    # 2026-11-30 00:07 PST 轮热点榜自查补封：freellmapi.net 是免费 LLM API
    # 目录站（罗列 30 个免费 API、按模型对比筛选，本身不是能直接用的
    # 工具），按目录页口径封整个域名
    "freellmapi.net",
    # 2026-11-30 21:37 PST 轮热点榜自查补封：trustaria.co（Aria Ads）是
    # AI 应用广告网络（发布者/广告主注册接入、集成展示广告赚钱；站内收益
    # 估算器只是营销页上的小组件），点开不能直接用工具；按 trophy.so
    # B2B 服务平台口径封整个域名
    "trustaria.co",
    # 2026-12-01 06:37 CST 轮热点榜自查补封：bulkrouter.com 是统一 LLM
    # API 平台（一把 key 调 Claude/GPT/Gemini/DeepSeek 等多个模型，低于
    # 官方价按量计费；站内是模型价目与 key 管理页，没有点开就能直接用的
    # 浏览器工具），按 toklab.ai 纯 API 平台口径封整个域名
    "bulkrouter.com",
    # 2026-12-01 06:37 CST 轮热点榜自查补封：yikonglu.com（一孔录）是
    # 《论语》等经典的在线阅读站（按篇按章排原文、配读法与注本说明，另有
    # 读音速查与年历小功能），核心是读内容、不是能直接用的工具；按
    # samsara.pauoliver.net 文章站口径封整个域名
    "yikonglu.com",
    "publishyoursaas.com", "listmaro.com", "secretpass.com",
    "myzucoins.org", "fundraisebase.com", "importz.fi", "gpt288.com",
    "pluginpeer.com", "alook.ai", "applylah.com", "fast.io",
    "intakerun.com",
    # 2026-11-17 扩源实测封禁（DevHunt 首批 129 条，描述自述即非浏览器工具）：
    # rustable.app 是原生数据库客户端；micronotch.app 是 Mac 工具栏应用；
    # trina.app 须装到公司自有服务器；infracanvas.app 须安装 agent；
    # lookbk.dev 是 Claude Code 等的 agent skills 资料库；
    # uniroute.app / kennmarq.com / sully.ai / modellix.ai 是纯 API 平台；
    # strg.com 是 S3 存储服务；haipay.net 是支付基础设施；
    # cadenya.com 是托管运行时；usagerail.com 是 SDK；
    # mailkube.com 是交易邮件 API 服务；foragent.io 是给 AI 代理的电话
    # 号码服务；tenpace.com 的 Review Router 是 GitHub→Slack 路由服务
    "rustable.app", "micronotch.app", "trina.app", "infracanvas.app",
    "lookbk.dev", "uniroute.app", "kennmarq.com", "sully.ai",
    "modellix.ai", "strg.com", "haipay.net", "cadenya.com",
    "usagerail.com", "mailkube.com", "foragent.io", "tenpace.com",
    # 2026-11-17 扩源实测封禁（DevHunt 第二批，人工抽查 103 条在榜条目）：
    # wtfm.sh 是 Claude Code/Codex 插件；cuehq.social 是 MCP 服务器；
    # eased.dev 是 React 动效组件库；raziel.co 是 API + MCP 服务器；
    # skilder.ai 把 Agent Skills/MCP 打包成插件；apilabs.ai 是 Claude Code
    # 插件/技能；lowrouter.ai 是 AI 网关 API；autorouter.com 是 Agent 编排
    # 服务；vidkraken.com 是下载 YouTube 视频的 REST API；sqlly.app 是原生
    # SQL 桌面客户端；caprock.dev 是 macOS 桌面应用；atriumkit.com 是 Chrome
    # 扩展；storesynk.com 是 Shopify-Webflow 集成服务；gnista.sh 监控编码
    # CLI；jilebi.ai 是云 Linux 虚拟机；aplite.ai 是自托管 OpenClaw 实例；
    # terminay.com 是桌面终端；uncensoredlabs.dev 是无审查模型 API；
    # remotejobsrock.com 是远程招聘版；symvibe.com 是编码 CLI 并行运行器；
    # eigenflux.ai 是 Agent 数据基础设施；bench47.com 是 Agent 软件工厂服务；
    # evoforge.cc 是代办任务的 Agent 服务；captapi.com 是社媒数据 API；
    # agentivity.io 是 AI 团队服务；gortex.ai 是决策 API；usetyton.com 是
    # Meta Pixel 代装服务；extraheadroom.com 是 macOS/Windows/Linux 菜单栏
    # 应用；gnsoftlab.com 的 NetIntel 是 Linux 边缘系统监控；mcpexplorer.com
    # 是 MCP 服务器目录；lassocut.com 是去背景 API；logoapi.sh 是 Logo API；
    # avastudio.com 是 Agent 接入服务；bearconnect.io 是 LinkedIn 自动化；
    # ibertechsolutions.co.uk 是网页设计公司页面；canopyapi.co 是亚马逊商品
    # 数据 API；stateofpixel.com 是 CI 视觉回归服务；motokoui.com 是 Next.js
    # SaaS 起手模板；pr-viz.com 是 IDE skill；oreoui.com 是图标素材库；
    # marketmee.app 是营销自动化服务；prodlaunch.xyz 是产品展示目录；
    # borehole.dev 是并购尽调服务；brewless.eu 是 Laravel 部署服务；
    # yt2wav.net 是 YouTube 转音频下载站；slcr.dev 是需求规范文档站；
    # zerotime.dev/thinker.sh 是 npx 安装的 CLI 工具；ac-bridge.com 是接
    # Claude Code 的智能灯桥接服务；kathe.app 是 Mac/Windows 桌面应用；
    # usestring.ai 是纯 API/MCP（/web-access 页只对 AI Agent 说话）；
    # usevoicy.com 是 Mac/Windows/Linux/iPhone/Android 听写应用
    "wtfm.sh", "cuehq.social", "eased.dev", "raziel.co", "skilder.ai",
    "apilabs.ai", "lowrouter.ai", "autorouter.com", "vidkraken.com",
    "sqlly.app", "caprock.dev", "atriumkit.com", "storesynk.com",
    "gnista.sh", "jilebi.ai", "aplite.ai", "terminay.com",
    "uncensoredlabs.dev", "remotejobsrock.com", "symvibe.com",
    "eigenflux.ai", "bench47.com", "evoforge.cc", "captapi.com",
    "agentivity.io", "gortex.ai", "usetyton.com", "extraheadroom.com",
    "gnsoftlab.com", "mcpexplorer.com", "lassocut.com", "logoapi.sh",
    "avastudio.com", "bearconnect.io", "ibertechsolutions.co.uk",
    "canopyapi.co", "stateofpixel.com", "motokoui.com", "pr-viz.com",
    "oreoui.com", "marketmee.app", "prodlaunch.xyz", "borehole.dev",
    "brewless.eu", "yt2wav.net", "slcr.dev", "zerotime.dev",
    "thinker.sh", "ac-bridge.com", "kathe.app", "usestring.ai",
    "usevoicy.com",
    # 2026-11-22 03:07 CST 轮：VoiceVibe 是 Windows/macOS/Linux 桌面
    # 语音助手应用（官网写明 Available for Windows 10+、macOS 14+、
    # Linux X11），须下载安装才能用，不是浏览器里直接用的工具；
    # 标题不露痕迹，标题门拦不住，域名封禁
    "voicevibe.ai",
    # 2026-11-22 19:37 CST 轮：HomeBrain 是家用硬件小盒子（本地 AI、私有云、
    # 密码库都跑在自家设备上），官网写明“Open source, and installable today.
    # Runs on Ubuntu 24.04 or later... even on a Raspberry Pi 5”，且硬件仍
    # 是原型、只能加入等候名单，点开网站本身不能用工具；标题只说“private
    # cloud box, local agent”，标题门与实测都拦不住，域名封禁
    "homebrain.house",
    # 2026-11-22 19:37 CST 轮：osssoftware.org 是开源替代品目录站（“Alternative
    # to: Product Hunt / Notion / Trello …”逐条列产品、链到各产品官网），本身
    # 不是能直接用的工具；Disposable Email Checker 是纯 REST API（文档页只有
    # GET /check 接口说明，无浏览器界面），同纯 API 平台，域名封禁
    "osssoftware.org", "disposable-email-checker.ara-v1.workers.dev",
    # 2026-11-21 08:37 CST 轮：saturnsql.com/context-layer 是付费 SaaS
    # （€29/人/月 Pro 套餐）数据库上下文层产品的营销页，须注册付费并接入
    # 自有数据库、经 MCP 使用，页面本身不是点开能用的工具；同已封的
    # TokLab 等纯 API/MCP 平台，域名封禁
    "saturnsql.com",
    # WhyArc：实测首页是 iPhone 应用落地页（App Store 链接 7 处），不是网页工具
    "whyarc.com",
    # 2026-11-23 04:07 CST 轮：Fission Agents 是统一 AI 模型 API 平台
    # （“View API passes”、$5 一次性 API 通行证、共享 AI 预算），站内无
    # 点开能直接用的浏览器工具；同已封的 TokLab 等纯 API 平台，域名封禁
    "ai.fissionagents.com",
    # 2026-11-24 13:07 CST 轮：Woolly 是本地记忆 API/CLI 工具（“Runs on
    # your machine”“A local API with TypeScript and Python clients”、
    # 须在本地跑 woolly check），官网本身只是营销页，点开不能用工具；
    # 2026-11-17 就已混进当日归档（zh_title 一直为空才被发现）；标题
    # “local mem0-compatible memory API”不露下载痕迹，标题门拦不住，
    # 同已封的 TokLab 等纯 API/本地工具，域名封禁
    "usewoolly.com",
    # 2026-11-24 06:37 CST 轮：AI X Tool（aixtool.xyz）是 AI 工具目录站
    # （“AI Tool Directory”“3,151 tools indexed”），本身不是能直接用
    # 的工具，目录页一律拦，域名封禁
    "aixtool.xyz",
    # 2026-11-25 22:37 CST 轮：OpenEight 是 AI 智能体治理控制面，
    # 核心是 Python SDK + LangChain 集成 + API key，须安装 SDK 接入
    # 自有智能体才能用，官网本身只是营销页，点开不能用工具；
    # Avva 是把个人专业经验发布成 MCP 供他人 AI 查阅的平台，
    # 成品是 MCP 端点、供 AI 调用而非人在浏览器里直接用的工具；
    # 同已封的 TokLab、Hookr 等纯 API/MCP 平台，域名封禁
    "openeight.ai", "avva.chat",
    # 2026-11-25 22:37 CST 轮（同轮抽查补封 4 个）：One Fairway 是浏览
    # 器 3D 高尔夫游戏（onefairwaygolf.com/play），纯游戏一律拦；
    # bouncemarket 是押注小球掉落方向的预测市场游戏（余额/份额/
    # 排行榜），不是工具；LaunchPulse 是付费代投服务（把产品分发到
    # 100+ 目录、买家雷达、营收归因，$29–299），售卖页本身不是点
    # 开能用的工具；Cyber（cyber.askgina.ai）是网络安全事件日报/
    # 资讯聚合（每小时重建的事件登记），新闻类一律拦，域名封禁
    "onefairwaygolf.com", "bouncemarket.minhanhday.com",
    "pulse.statementflow.win", "cyber.askgina.ai",
    # 2026-11-27 15:37 CST 轮：Flatkey 是统一 AI 模型 API 平台
    # （“One API key for multiple AI models”、调 API 生成 + GPU 租赁，
    # Tools 页是“1,000+ AI tools, one key and one balance”的 API 目录，
    # Playground 须注册后在控制台里试模型，首页本身不是点开能用
    # 的工具；同已封的 TokLab、01router 等纯 API 平台，域名封禁）
    "flatkey.ai",
    # 2026-11-28 12:37 CST 轮：SonoJS API 是免费 Fake REST API 平台
    # （"Free fake REST APIs with live JSON"、十个共享演示数据集，
    # 供前端开发调 API 做原型；站内 Playground 只是 API 测试台，
    # 产品本身是 API 端点而非浏览器里直接用的工具；同已封的
    # TokLab、01router、bloque.run、flatkey.ai 等纯 API 平台，域名封禁）
    "sonojs.com",
    # 2026-11-24 06:37 CST 轮：Everything Is Outdated
    # （everythingisoutdated.dev）是标题自带 (Game) 的终端主题纯游戏，
    # 按游戏口径（纯游戏一律拦）封禁；整站即游戏，域名封禁
    "everythingisoutdated.dev",
    # 抽查确认不是在线工具（2026-11-16 第五轮）：原生 iPhone/iPad/Mac 笔记应用，
    # 首页主推原生应用下载，网页版只是附属，不符合“完全在网站上就能用”
    "remindly.com",
    # 抽查确认不是在线工具（2026-11-16 第六轮，ListBulb 接入首批 22 条
    # 逐条审描述后封禁）：AI Rank Inspector 是 Chrome 扩展；
    # Battery Orbit 是 Mac 菜单栏应用；Interview Clozo（clozo.ai）是 Mac
    # 桌面应用；Buildingnow 是播客+邮件订阅，不是工具；BuzzLaunches /
    # PeekLaunch / Launchgp / MegaLaunch 是新品发布与发现目录站；
    # Dotleadlist 是卡车线索售卖服务；FieldForm Templates 是模板文件
    # 下载库；Ibuildinpublic 是 builder 社区；Indish Marketer 是营销
    # 自动化代运营服务；Ecommerce Data API 是付费 REST API，不是能在
    # 浏览器里直接用的工具
    "airankinspector.com", "batteryorbit.app", "clozo.ai",
    "buildingnow.fm", "buzzlaunches.com", "peeklaunch.com",
    "launchgp.io", "megalaun.ch", "dotleadlist.com",
    "fieldformtemplates.com", "ibuildinpublic.com",
    "indishmarketer.com", "ecommercedataapi.com",
    # 抽查确认不是在线工具（2026-11-16 第六轮，ListBulb 抽查实测）：
    # Matikiri 上榜描述写的是“AI 音乐工具、可生成节拍”，但实测官网
    # 是印尼语 K-Pop 音乐流媒体站（首页 0 处 AI/编曲相关内容，链接
    # 全是歌曲页、榜单与曲库），没有能用的工具，属内容站而非工具站
    "matikiri.net",
    # 抽查确认不是在线工具（2026-11-16 午间轮）：Vindle 是 iPhone/iPad
    # 每日猜车游戏，官网主推 TestFlight 内测下载，不是能在浏览器里
    # 直接用的网页工具；标题不露痕迹，标题门拦不住，域名封禁
    "vindle.app",
    # 抽查确认不是在线工具（2026-11-17 凌晨轮实测）：
    # Solipsist 是本地安装的 Markdown 编辑器（curl | sh 安装，在本机
    # 跑 localhost:3000 服务），要下载安装才能用，不是浏览器里直接
    # 用的工具；RightNow AI 是开源模型推理 API 落地页，站上没有能直
    # 接用的工具，只能写代码调 API；Sample 是 Android 音乐播放器，
    # 官网只给 APK 下载（留邮箱发下载链接），手机应用不算在线工具；
    # Dustify 演示本身静音，实际播放必须连接 Spotify Premium，核心
    # 功能不在站内完成，不算“完全在网站上就能用”
    "solipsist.sh", "rightnowai.co", "sample-music-player.netlify.app",
    "dustify.org",
    # 抽查确认不是在线工具（2026-11-18 13:37 轮实测）：Security Zines 的
    # AWS 页是手绘 zine 合集的售卖页（12 卷 $99，单卷 $15），卖的是付费
    # 阅读内容，站上没有能直接用的工具；标题带 "zines" 但标题门未覆盖，
    # 域名封禁
    "securityzines.com",
    # 抽查确认不是在线工具（2026-11-18 16:07 轮实测）：Incredible Agents
    # 是 Mac/Windows 桌面应用（官网 "Download for Mac/Windows"），实测
    # 命中 download_platform 信号，但被 "Agents work in your browser"
    # 触发豁免放行——豁免句说的是桌面智能体在浏览器里操作，别的东西，
    # 不是工具本身在浏览器里用；UI Verify 是视觉回归测试服务，用之
    # 前须把 @uiverify/* 包接进自家测试并跑 CI（站上写 "fetch
    # install.md with curl"），不是点开就能用的工具，探查信号够不着
    # 这种写法；两站域名封禁
    "incredible.one", "uiverify.ai",
    # 抽查确认不是在线工具（2026-11-18 16:07 轮自查补漏）：Beacon MCP 是
    # Chrome 扩展 + 中继服务（官网第一步就是 "Install the extension /
    # Load the Chrome extension"），没有扩展用不了；浏览器扩展不收。
    # 探查信号够不着这种写法（extension_install 要求 install 后紧跟
    # 浏览器名），域名封禁
    "trybeacon.space",
    # 抽查确认不是在线工具（2026-11-18 11:37 PST 轮实测，本轮热点/时间线
    # 泄漏 10 条）：joelriley.com/fun-with-trainers 是个人博客文章（讲单车
    # 训练器 Web Bluetooth 实验，工具本身只是文中链接）；sourcepost.dev
    # 是 AI 代理供应商/服务/API 目录站；kradle.ai 是 Minecraft 多智能体
    # 基准榜单与回放结果页，站上跑不了评测；intrusive.ai 是开源攻击模拟
    # 平台（AGPL，Operator/Interceptor 须自托管安装），站上没有能直接用
    # 的工具；transposeany.com 是 Chrome 扩展落地页（须安装扩展）；
    # yashmouje.com/record 是个人互动散文页（金唱片主题的十二件事，内容
    # 站）；shown.simdijinkins.com 是 Show HN 全量存档/目录站；
    # scififutures.vercel.app 是科幻技术成熟度互动科普页（内容站）；
    # rshekhar.com/voyager 是旅行者 1 号互动拆解页（内容站，非工具）；
    # voxoria.ai 是纯 API/MCP 营销数据平台，定价对比页是参考页（同已封
    # 的 TokLab 等纯 API 平台）
    "joelriley.com", "sourcepost.dev", "kradle.ai", "intrusive.ai",
    "transposeany.com", "yashmouje.com", "shown.simdijinkins.com",
    "scififutures.vercel.app", "rshekhar.com", "voxoria.ai",
    # Tabletop：Google Labs 是实验展示站，labs.google 根地址是目录页；
    # 其实测 tabletop.google/about 是仅限邀请的候补名单落地页，访客无法
    # 直接使用工具（2026-11-16 时间线泄漏：Tabletop 链到 labs.google 根地址）
    "labs.google",
    # LabShelf：VS Code 扩展型研究资料库（官网标题“A research library
    # for VS Code”、主推 Install for VS Code / Marketplace 扩展，论文与
    # 稿件都存在本地文件夹里），须装 VS Code 扩展才能用，不是浏览器里
    # 能直接用的工具（2026-12-06 09:37 CST 轮：已进热点榜；标题门同步
    # 加“in VS Code”规则；离线验过全库 7547 条，只多拦本条与另一条同
    # 类 VS Code 扩展，0 误伤）
    "labshelf.org",
    # 2026-12-05 23:07 CST 轮当日归档自查补封（实测确认）：
    # Advent of AI Slop（advent-of-slop.quesma.com）是 24 门 vibe-coding
    # 提示日历，day/5“Pelican on a bike”是让访客按提示自己去 vibe-code
    # 一个鹈鹕骑车 demo 的提示页，页上没有任何能直接用的工具；24 扇门
    # 同类内容，整站封域名，防止后续 day/6、day/7 再漏进来
    "advent-of-slop.quesma.com",
    # 抽查确认不是在线工具（2026-11-16 晚间轮，浏览器实测）：CodeGraphy 是
    # 本地优先的 AST 代码图 + 11 工具 MCP 服务器，首页主推
    # `pip install codegraphy-lite`，浏览器里只有固定示例项目的界面预览，
    # 无法上传/分析自己的代码库；Pro 购买按钮还链到一个无关 Telegram 账号
    "codegraphy.software",
    # 抽查确认不是在线工具（2026-11-16 16:00 轮，浏览器实测本轮 9 条新品，
    # 6 条泄漏）：LingoMic 是 Chrome 扩展 + Windows 桌面应用，核心功能要
    # 安装扩展/客户端；ByteVoice 只有 macOS 桌面应用下载；Notebook to Notes
    # 是 19 美元 macOS 付费应用（.dmg 下载）；StateWeave 是给编码智能体
    # 做沙箱测试的平台，要装 sw CLI 才能用；UI SDK 是供智能体生成 UI 的
    # 行为库/SDK（同第二轮已封的 JS 组件库）；go.cal.com 短链本轮链到
    # Product Hunt 的 Cal.com Companion Apps，即 iOS/Android 原生应用 +
    # 浏览器扩展；apps.shopify.com 是 Shopify 应用商店（同已封的
    # apps.apple.com / play.google.com），时间线里的 AgentWatch 即链此
    "lingomic.com", "bytevoice.app", "notebooktonotes.com",
    "stateweave.net", "ui-sdk.dev", "go.cal.com", "apps.shopify.com",
    # Black Pixel：69 字节 PNG 的 NFT 收购 dossier 销售页（413 ETH 买断、
    # 出价、询价表单与收藏条款），内嵌的解剖演示只能看固定文件、不能处理
    # 自己的数据，不是能直接用的工具（2026-11-16 16:00 轮补位条目实测）
    "black-pixel-1x1.vercel.app",
    # Glifa：macOS 桌面 Markdown 编辑器，需 Apple Silicon 与 macOS 15，
    # 付费下载（2026-11-16 16:00 轮补位条目，Product Hunt 页实测）
    "glifa.app",
    # 抽查确认不是在线工具（2026-11-16 16:00 轮，时间线补翻 7 条时实测）：
    # Papyras 是写手文章站（SEO 指南与评测合集），不是工具；
    # Findy 是 macOS 桌面文件搜索应用（11 美元买断，须装客户端）；
    # Kafkador 是自托管 Kafka 控制台，要 Docker / jar 或装桌面应用；
    # Fluid 是语音模型 API（按分钟计费的 speech-to-speech 模型页）；
    # Blomma 是手机应用（官网主推 Download the app），/orgs 是创始机构
    # 候补名单页，都没有能在浏览器里直接用的工具
    "papyras.com", "getfindy.xyz", "codestreamlab.com",
    "kugelaudio.com", "blomma.com",
    # Intelligent Eyewear：三星 AI 智能眼镜硬件产品页（Warby Parker /
    # Gentle Monster 联名，需配手机蓝牙使用，购买走零售店），不是工具
    # （2026-11-16 16:00 轮，时间线补翻时实测）；samsung.com 是硬件商城，
    # 不托管网页工具
    "samsung.com",
    # 抽查确认不是在线工具（2026-11-16 午后轮，浏览器实测）：Aven App Agent
    # 是给开发者把 AI 助手嵌进自家应用的 SDK，官网只有“选 SDK、注册任务”的
    # 接入指引，浏览器里无法直接使用，不是能直接用的工具
    "avenappagent.com",
    # 抽查确认不是在线工具（2026-11-16 晚间轮，浏览器实测）：Jensen World
    # 链到 mods.factorio.com，是 Factorio 游戏 mod 下载页，需要先装游戏
    # 再下载 mod 才能用，不是“在网站上就能用”的工具；标题门同步加 \bmod\b
    "mods.factorio.com",
    # 抽查确认不是在线工具（2026-11-16 21:00 轮，浏览器实测）：Candela 是
    # macOS 桌面应用（Apple Silicon + macOS 15，官网写“Free to try. Just
    # download it.”和“Move Candela to Applications”），须下载安装才能用，
    # 不是能在浏览器里直接用的工具；标题不露痕迹，标题门拦不住，域名封禁
    "livoni.software",
    # 抽查确认不是在线工具（2026-11-16 22:00 轮，本轮 9 条新品，5 条泄漏）：
    # Prettywhale 链到 VS Code Marketplace 扩展下载页；Offline PDF Desk
    # 链到 Gumroad 商品页（单个 HTML 文件，需下载才能用）
    "marketplace.visualstudio.com", "gumroad.com",
    # 抽查确认不是在线工具（2026-11-19 03:37 轮，浏览器实测）：The Calm
    # Creator Mastermind 链到 davidspinks.com/mastermind，是 400 美元/月的
    # 团体教练 Mastermind 售卖页（申请表 + 报名截止日期），没有能在浏览器
    # 里直接用的工具（2026-11-17 日报泄漏）
    "davidspinks.com",
    # 抽查确认不是在线工具（2026-11-19 03:37 轮，浏览器实测）：ToolJet
    # 首页 tooljet.com 是低代码平台营销页（客户 logo、证言、案例表，结尾
    # "Free to start" 注册引导），站上没有能直接用的工具；产品本身须注册
    # 云端账号或自托管部署，不是点开就能用的工具
    "tooljet.com",
    # 抽查确认不是在线工具（2026-11-19 05:07 轮，curl 实测）：AI Stack Lab
    # 首页是 AI 工具定价数据目录站（Tools/Compare/Best picks/Price changes，
    # 34 个工具的价格与快照），点开是工具清单与比价页，不是工具本身；计算器
    # 只是其中一个子栏目，热点榜链的是根地址目录页，按目录页封禁
    "ai-stack-lab-wherebeing.pages.dev",
    # 抽查确认不是在线工具（2026-11-19 05:07 轮，curl 实测）：Globus 是
    # 每日新闻产品（One edition a day of the stories that matter），iPhone
    # 应用（Designed for iPhone，Free for 7 days 试用），新闻 + 手机应用双重
    # 泄漏，标题里的 (iOS) 也露了痕迹
    "globus.earth",
    # 抽查确认不是在线工具（2026-11-21 01:37 轮，浏览器实测）：RMRFBench
    # 是 AI 智能体删文件基准的排行榜与结果报告站（排行榜、事件报告、方法论
    # 文章），站上跑不了评测、没有能直接用的工具，是报告/内容站；
    # FreeLLM 自称 "comprehensive directory of free LLM API"，是免费大模型
    # API 目录站（534 个模型清单与配置片段），目录页不收，Playground 只是
    # 其中一个子功能，热点榜链的是根地址目录页
    "rmrfbench.com", "freellm.net",
    # 抽查确认不是在线工具（2026-11-19 05:07 轮，curl 实测）：AI Portrait
    # Prompts 是 55 条人像提示词静态合集（Browse 55 tested prompts，复制粘贴
    # 进 ChatGPT/Midjourney/DALL-E），站上没有交互工具，同已封的提示词库
    # promptcrate.pages.dev，属内容站；What Is Localhost 是 localhost 互动
    # 科普指南（A field guide，分章讲解概念），没有能用的工具，同已封的互动
    # 科普页 scififutures / rshekhar.com/voyager，属内容站
    "aiportraitprompts.com", "whatislocalhost.com",
    # 抽查确认不是在线工具（2026-11-16 23:00 轮，浏览器实测本轮 6 条新品，
    # 3 条泄漏）：Codjiva 是 macOS/Windows/Linux 桌面应用（官网“Free, for
    # macOS, Windows and Linux”“Pick the build for your system”），须下载安装；
    # Localhost2137 是本地服务模拟运行时，`pnpm add -g localhost2137` 全局
    # 安装后跑在本机，不在浏览器里用；Flintty 是 Mac 终端应用（Apple Silicon
    # + macOS 13，官网“A Mac app”），须下载安装；三者标题均不露痕迹，标题门
    # 拦不住，域名封禁
    "codjiva.aay.sh", "localhost2137.dev", "flintty.com",
    # 抽查确认不是在线工具（2026-11-16 23:30 轮，浏览器实测本轮 4 条新品，
    # 3 条泄漏）：Mnestiq 是 Python SDK（pip install mnestiq，仪表盘只跑在
    # 本机），须下载安装才能用；InvoiceForge 链到 Codester 代码市集商品页
    # （25 美元 JS 库购买/下载页），不是能直接用的工具；两者标题均不露痕迹
    "mnestiq.com", "codester.com",
    # 抽查确认不是在线工具（2026-11-17 00:30 轮，浏览器实测本轮 9 条新品，
    # 2 条泄漏）：Torsher 是 Jellyfin/*ARR 平替的 Docker 自托管媒体服务，
    # 官网 demo 只是假数据的电视界面展示，真正工具须自己部署 Docker 才能用；
    # CoderBaba 是终端 AI 编程助手，`npm install -g coderbaba` 装到本机跑，
    # 不是能在浏览器里直接用的工具；两者标题均不露痕迹，标题门拦不住，域名封禁
    "torsher.app", "coderbaba.si",
    # 抽查确认不是在线工具（2026-11-17 02:40 CST 轮，浏览器实测本轮 7 条新品，
    # 4 条泄漏）：View（useview.app）是 Mac 桌面应用（Download for Mac，
    # "No browser in a trench coat"），须下载安装；Netrix 是 Windows 桌面
    # SSH/SFTP 客户端（Tauri，下载 .exe 安装包），须下载安装；Qube 是面向
    # 企业的加密会议室 SaaS 服务（卖的是会议服务与安全巡检，不是点开能用的
    # 工具本身）；wheelgap 是 PyPI 缺失 wheels 的 pip 安装索引页（须 pip
    # install 下载安装），不是能在浏览器里直接用的工具；四者标题均不露痕迹
    # 抽查确认不是在线工具（2026-11-17 03:00 CST 轮，浏览器实测）：
    # Lirico 是 Windows 桌面应用（官网“free · Windows 10 & 11”、
    # “Starts with Windows”“More info → Run anyway”），歌词显示在
    # 任务栏里，须下载安装才能用；标题只写“lyrics in your taskbar”，
    # 标题门拦不住，域名封禁；标题门同步加 \btaskbar\b
    "getlirico.pages.dev",
    # 抽查确认不是在线工具（2026-11-17 03:37 CST 轮，浏览器实测本轮 6 条新品，
    # 2 条泄漏）：Chisle 是 Claude Code 插件（npx 安装进编码助手才能用），
    # 不是能在浏览器里直接用的工具，标题门同步加 \bplugin\b；box.simular.ai
    # 是给 AI 智能体配云电脑的 MCP 服务（须注册账号、接 MCP 才能用），官网
    # 只是落地页与接入手册，不是点开能用的工具本身；两者标题均不露痕迹
    # 抽查确认不是在线工具（2026-11-17 05:40 CST 轮，浏览器实测本轮 5 条新到
    # 热点，4 条泄漏）：Compass Post 是 iPhone/Android 手游（官网“Scan with
    # your phone. iPhone opens the App Store, Android opens Google Play”），
    # 网页只有截图和介绍，须下载应用才能玩；Annotations 是 Obsidian 桌面应用的
    # 插件（社区插件页，须装 Obsidian 1.8.7+ 才能用），不是能在浏览器里用的
    # 工具；ShowStartup 是独立产品发布目录站（Browse launches/collections/
    # categories），本身是目录页，不是工具；sourcesli.st 是 Debian ISO 下载
    # 辅助站（标题即 Download Debian，核心是按架构列 ISO 下载按钮与校验和），
    # 成果就是下载文件，是下载页；四者标题均不露痕迹，标题门拦不住，域名封禁
    "compasspost.nodewires.com", "community.obsidian.md",
    "showstartup.com", "sourcesli.st",
    "chisle.jaypokale.me", "box.simular.ai",
    "useview.app", "netrix-console.com", "qube.so",
    # 抽查确认不是在线工具（2026-11-17 07:00 轮，浏览器实测本轮 5 条新品，
    # 3 条泄漏）：Standard Support 是“AI 智能体提交工单的约定”规范文档站，
    # 站上只有规范文本与参考实现说明，没有能直接用的工具；NOS 是 Rust 写的
    # x86-64 hypervisor 操作系统，/en/demo 是演示视频解说页，系统本身须装到
    # 裸机服务器上才能用；Brewlet 是 Kubernetes 运行时管理工具（git clone +
    # make build 装到集群里），不是能在浏览器里直接用的工具；三者标题均不露痕迹
    "standardsupport.dev", "nos-os.tech", "brewlet.sh",
    # 抽查确认不是在线工具（2026-11-17 13:37 CST 轮，浏览器实测本轮 3 条新到
    # 热点泄漏）：Fluxtail 链到 indielaunches.com 的项目页，是新品发布目录站
    # 的条目页，不是工具本身；FocusBlock 链到 Edge 扩展商店页，是浏览器扩展；
    # Blobby 是 Mac/Windows/Linux 桌面应用（官网“Download free”、项目存在
    # 本机文件夹），须下载安装才能用；三者标题均不露痕迹，标题门拦不住，域名封禁
    "indielaunches.com", "microsoftedge.microsoft.com", "useblobby.com",
    "bit.ly", "t.co", "goo.gl", "tinyurl.com", "ow.ly", "is.gd",
    "buff.ly", "cutt.ly", "rebrand.ly", "shorturl.at",
    # 抽查确认不是在线工具（2026-11-17 20:07 CST 轮，浏览器实测本轮 7 条新品，
    # 3 条泄漏）：Main Street Wealth 的 /datasets 是数据授权主题的文章页
    # （页脚自称 article、附 CSV/JSON 下载链接），不是能直接用的工具；
    # Agents in the Wild 的 /mcp-server 是 MCP 服务器接入手册（服务地址与
    # 工具说明），须接 MCP 客户端才能用，站上没有能直接搜的界面；
    # Save North Korea 的 /watch 是朝鲜动态监测仪表盘（导弹发射、朝中社
    # 露面、制裁名单），核心是时事新闻内容，不是工具；三者标题均不露痕迹
    "mainstreetwealth.ai", "agentsinthewild.co", "savenorthkorea.org",
    # 抽查确认不是在线工具（2026-11-17 22:37 CST 轮，补翻 13 条旧日归档
    # Product Hunt 条目时实测）：Cookie Away 是 Chrome 扩展官网（首页自称
    # free open-source Chrome extension，功能是自动拒 cookie 横幅），
    # 浏览器扩展不在收录范围；Degla AI 是无人机自主飞行系统（自然语言
    # 指令派无人机出任务、看演示视频），官网只是硬件产品展示站，不是
    # 浏览器里能用的工具；Nexus（trynexus.io）只有等候名单与预约演示，
    # 点开用不了工具本身；RankSpot 是给智能体用的 SEO/MCP 执行层
    # （mcp.rankspot.ai，接 Claude/ChatGPT 等智能体才能用），站上没有能
    # 直接用的工具；polyroom.ai 首页渲染后只有站名、无任何可用内容，
    # 无法验证为网页工具；五者标题均不露痕迹，标题门拦不住，域名封禁
    "cookieaway.com", "degla.ai", "trynexus.io", "rankspot.ai",
    "polyroom.ai",
    # 抽查确认不是在线工具（2026-11-18 08:07 CST 轮，浏览器实测本轮 2 条新到
    # 热点）：MacAudio 是原生 Mac 菜单栏音量混合器（官网“Native Mac volume
    # mixer … from your Mac's menu bar”），须下载安装才能用，不是浏览器里
    # 直接用的工具；首页是 JS 空壳（静态 HTML 仅 1.6KB），实测探查不到下载
    # 信号；标题“Best volume mixer on Mac?”也不露痕迹，标题门同步加
    # \bon\s+mac\b；域名封禁
    "macaudio.app",
    # 抽查确认不是在线工具（2026-11-17 23:07 CST 轮，浏览器实测本轮 10 条新品，
    # 3 条泄漏）：Flexible Sim 链到 JetBrains Marketplace 插件页，是 JetBrains
    # IDE 插件（须装 IDE 与 Julia/Python/OpenModelica 运行时），不是浏览器里
    # 能直接用的工具；Darkroom Finder 是摄影暗房目录站（按城市/邮编找暗房），
    # 本身是目录页；Kompromat 是开源协议 + CLI 工具（须安装 kompromat 命令行），
    # 不是能在浏览器里直接用的工具；三者标题均不露痕迹，标题门拦不住，域名封禁
    "plugins.jetbrains.com", "darkroomfinder.org", "kompromat.sh",
    # 抽查确认不是在线工具（2026-11-18 00:07 CST 轮，浏览器实测本轮新品）：
    # Quebec（quebec.yarn.so）是纯 API 平台：curl 建 key、按音频时长付费、
    # 调 /transcribe 接口拿词级时间戳，站上没有能在浏览器里直接用的工具，
    # 同 TokLab；Alloy CSS 示例页（alloyhtml.com/example.html）是 CSS 组件
    # 库的静态演示页（自述“假数据、无 JavaScript”），库本身须安装使用，
    # 页上没有能用的工具；两者标题均不露痕迹，标题门拦不住，域名封禁
    "quebec.yarn.so", "alloyhtml.com",
    # 抽查确认不是在线工具（2026-11-18 00:07 CST 轮，复查时间线旧条目）：
    # Mirrors（mirrors.dev）是给生产环境 AI 智能体做上下文编排的基础设施，
    # 须 npm install mirrors-sdk 并用 API key 在自己的智能体代码里接 API/MCP，
    # 核心功能不在站内完成，同已封的纯 API/SDK 类（uniroute、usestring.ai、
    # flowmails.net）；网页后台只是规则管理，不能单独算“完全在网站上就能用”
    "mirrors.dev",
    # 抽查确认不是在线工具（2026-11-18 01:07 CST 轮，浏览器实测本轮 3 条新到
    # 热点，3 条泄漏）：Barnacle 是手机 AI 应用（Picture in Picture 浮窗助手，
    # 官网主推 Join the waitlist，须装手机应用才能用），不是浏览器里直接用的
    # 工具；Confidential Cloud 的链接本身就是控制台登录页（须注册登录才能进
    # 实例管理），且是云虚拟机服务，不是点开能用的工具；Kerala Botanics 是
    # 阿育吠陀护肤品网店（所谓“给 AI 购物智能体的谜题”只是店内噱头），
    # 是电商站不是工具；三者标题均不露痕迹，标题门拦不住，域名封禁
    "barnacle.qa", "confidential.ai", "keralabotanics.com",
    # 抽查确认不是在线工具（2026-11-18 01:07 CST 轮，浏览器实测本轮 1 条新到
    # 时间线条目）：Cala Radio 的链接是硬件收音机制作日志长文（回收 Beoplay
    # A1 扬声器单元、自制铝壳胡桃木机身的实体收音机，页内无电台列表、无播放
    # 控件、无音频流，Files 一节全是 .FPD/.STL/.PDF 设计文件与 GitHub 零件
    # 清单），收听须拥有或自制实体设备，不是能在浏览器里直接用的工具；
    # 标题不露痕迹，标题门拦不住，域名封禁
    "cala.studio",
    # 抽查确认不是在线工具（2026-11-18 01:37 CST 轮，浏览器实测本轮 8 条新品，
    # 2 条泄漏）：Atlas 是给 AI 智能体做网页上下文的确定性编译基础设施，
    # 核心是 workspace + API key 的 REST API / SDK / MCP（同已封的 TokLab、
    # uniroute.app 等纯 API 平台），Playground 只是工作台入口、点开仍是落地页，
    # 没有免登录能直接用的工具；athrael.net/courses/gpu-inference 是一门
    # GPU 推理短课程（章节课文 + 可运行图解），内容站而非工具站；两者标题
    # 均不露痕迹，标题门拦不住，域名封禁
    "atlas-compiler.com", "athrael.net",
    # 抽查确认不是在线工具（2026-11-18 08:37 CST 轮）：Roxy Island 是 Roblox
    # 平台上的教育游戏，点 Play 要下载安装 Roblox 客户端才能玩，不是“完全
    # 在网站上就能用”的浏览器工具；标题不露痕迹，标题门拦不住，域名封禁
    "roblox.com",
    # 抽查确认不是在线工具（2026-11-18 12:07 CST 轮，浏览器实测本轮热点）：
    # TEA Ecosystem 是 Elm 架构各语言实现的框架目录站（Featured / Recently
    # added 列表，链出到各框架仓库与官网），站上没有能直接用的工具，本身
    # 是目录页；标题不露痕迹，标题门拦不住，域名封禁
    "tea.rinn7e.com",
    # 抽查确认不是在线工具（2026-11-18 13:07 CST 轮，浏览器实测本轮新到
    # 热点）：Motif 是实体贴纸追踪器硬件产品的预售页（Reserve for $1、
    # 纸一样薄的追踪器贴在水杯上），须购买硬件才能用，站上没有能在浏览器
    # 里直接用的工具；标题只写“a tracker thin enough to be a sticker”，
    # 不露硬件痕迹，标题门拦不住，域名封禁
    # 抽查确认不是在线工具（2026-11-18 15:37 CST 轮，浏览器实测本轮 54 条
    # 新到里的 12 个可疑站 + 描述审 3 个）：aiwizard.ai 是 10,558 个工具的
    # 目录页；aiagentsinfo.com 是 513 个 AI 工具目录（角落虽有 Free tools
    # 子工具，但首页本身是目录）；fossdesk.com 是开源软件替代方案文章站；
    # zzlcs.xyz 是星露谷指南站（首页底部虽有作物成熟计算器，但主内容是
    # 种植/钓鱼/采矿指南）；workbuddyskill.com 是 WorkBuddy Skill 目录大全；
    # potatopleaseguide.online 是 88 篇《Potato Please》游戏指南库；
    # haira.ai 是 AI 招聘 SaaS 营销页，主功能须注册（仅 3 问题演示面试可
    # 免注册体验）；xpodcasts.com 是 X 长视频播客聚合站，只能看视频；
    # hostdealspro.com 是 Hostinger 优惠券/评测站（Savings Meter 与 Plan
    # Finder 只是购物辅助小部件）；momentscope.com 是直播摄像头聚合站，
    # 实测时无直播内容可看；toapis.com 与 ai.bayunzi.shop 是纯 API 平台/
    # API Key 分发服务（同已封的 TokLab）；ghost-prompter.com 是桌面提词器
    # 应用（描述自述 Desktop teleprompter）；标题均不露痕迹，标题门拦不住，
    # 域名封禁
    "aiwizard.ai", "aiagentsinfo.com", "fossdesk.com", "zzlcs.xyz",
    "workbuddyskill.com", "potatopleaseguide.online", "haira.ai",
    "xpodcasts.com", "hostdealspro.com", "momentscope.com",
    "toapis.com", "ai.bayunzi.shop", "ghost-prompter.com",
    "motif.blog",
    # 抽查确认不是在线工具（2026-11-18 18:07 轮，40 条缺翻译 Product Hunt
    # 条目逐条查站后封禁）：OffiAI 是 macOS 桌面应用（须从 GitHub 下载
    # 安装）；VB Notes 是桌面/手机笔记应用（须下载安装）；Kokonut UI 是
    # 开源 React 组件库（须用命令行装进自己项目才能用）；Horef Rings 是
    # Apple Watch/iPhone 应用（App Store 下载）；Replay 是 Mac 桌面录制
    # 应用（一次付费下载）；Spiik 是 iPhone/Mac 录音应用（须下载安装）；
    # kwatch 须装进自己的 Kubernetes 集群（自托管）；uRun 是实时模型
    # API 平台（须写代码调 API）；Zode 须装命令行客户端、开云端虚拟机
    # 给编程智能体干活；AppSumo 是团购销售页（Boost.space AgentOS 链到
    # 其销售页，工具真址不在此）；Templify 是手机视频模板应用（首页主
    # 推 1M+ Downloads）；S.Space 首页只有 "Getting ready"，暂未开放；
    # readywhen 是等候名单 + 活在邮件/WhatsApp 里的助理（点开用不了）；
    # Kairos 是 iPhone/iPad 个人数据分析应用（HealthKit 路径须 iPhone）；
    # SaaS Toolkit 的 /mcp 页是 MCP 接入说明（须先有账号再到 Claude /
    # ChatGPT / Cursor 里配置），不是点开即用的工具
    "offiai.app", "vbnotes.com", "kokonutui.com", "horef.app",
    "tryreplay.online", "spiik.io", "kwatch.dev", "urun.sh",
    "zode.dev", "appsumo.com", "templify.ai", "s.space",
    "readywhen.ai", "yourkairos.io", "saastoolkit.ai",
    # Waldo（2026-11-18 18:07 轮，浏览器实测）：wherobots.com/products/waldo/
    # 是营销/产品介绍页，页上对话界面只是 "a replay of a real Waldo session"
    # 的演示回放；真用须有 Wherobots Cloud 账号并接好数据目录/湖仓（S3
    # Iceberg 表、Databricks Unity Catalog 等），不是无需准备即可在浏览器
    # 里直接用的独立工具
    "wherobots.com",
    # Gridline（2026-11-18 23:07 CST 轮，curl 实测本轮新到时间线条目）：
    # gridlinegpu.com 是微调/批量推理 API 平台（"One API for fine-tuning,
    # distillation and batch inference"，OpenAI-compatible），站上只有
    # signup、文档与示例，没有能在浏览器里直接用的工具；同已封的 TokLab、
    # Quebec、atlas-compiler.com 等纯 API 平台；标题不露痕迹，标题门拦不住，
    # 域名封禁
    "gridlinegpu.com",
    # MIT 邮件课程（2026-11-19 00:07 CST 轮，curl 实测热点榜条目）：
    # htmaa.clarkdinnison.com 是 100 天邮件课程报名页，填邮箱后每天收一封
    # 课，站上没有能直接用的工具；标题门同步加 email course 规则
    "htmaa.clarkdinnison.com",
    # Dating Republican（2026-11-19 01:07 CST 轮，浏览器实测新到时间线条目）：
    # datingrepublican.com 是约会交友服务站（州/城市指南、约会建议文章、
    # 交友应用对比），不是转换器/计算器/编辑器这类点开即用的工具网站
    "datingrepublican.com",
    # ClearOffice Hub（2026-11-19 04:07 CST 轮，浏览器实测热点榜第 2 条）：
    # clearofficehub.com 是 Windows 桌面应用（FAQ 自述 "a Windows desktop
    # application"，"only available for Microsoft Windows"），须下载安装，
    # 不是点开就能在浏览器里直接用的工具网站；标题与摘要均不露痕迹，
    # 标题门与实测信号（缺 desktop application 信号）均拦不住，域名封禁
    "clearofficehub.com",
    # 抽查确认不是在线工具（2026-11-18 20:37 轮实测）：Beat（gobeat.ai）
    # 链到的就是 /auth/login 登录页，须 Google/邮箱登录且需邀请才能用，
    # 点开没有任何能直接用的工具；登录墙实测信号未覆盖，域名封禁
    "gobeat.ai",
    # 抽查确认不是在线工具（2026-11-19 05:37 CST 轮实测）：Eventkiwi
    # 是纯 API 事件上报与定时报告服务（须把 API 接进自己的应用、等邮件/
    # Telegram 定时报告），站内无点开即用的浏览器工具；同已封的 TokLab、
    # voxoria（纯 API 平台）；实测信号未覆盖，域名封禁
    "eventkiwi.com",
    # 抽查确认不是在线工具（2026-11-19 05:37 CST 轮实测）：Springrep
    # 是 Rust B-rep CAD 内核代码库，官网是文档页（"add the crate"、
    # cargo run），须下载安装 Rust/cargo 才能用，不是浏览器工具
    "springcraft-ai.github.io",
    # 抽查确认不是在线工具（2026-11-19 07:07 CST 轮实测）：Toggles
    # 是靠分析数据玩的开关小游戏（"Play a short season"、Leaderboards、
    # Daily Dispatch），站内简介自写"免费小游戏"；游戏不是工具，
    # 标题不露痕迹，实测信号拦不住，域名封禁
    "toggles.codewalkers.net",
    # 抽查确认不是在线工具（2026-11-19 07:07 CST 轮实测）：Space-Core
    # 是浏览器 MMO 太空游戏（首页自述 "a space game in your browser"）；
    # 游戏不是工具，域名封禁
    "space-core.at",
    # 抽查确认不是在线工具（2026-11-19 07:07 CST 轮实测）：Now It's by You
    # 是一首民谣，AI Song Contest 2026 决赛作品，可下载 FLAC 录音；
    # 艺术/歌曲项目不是工具，域名封禁
    "now.itsby.you",
    # 抽查确认不是在线工具（2026-11-19 07:07 CST 轮实测）：Escape Rooms
    # for Lateral Thinkers 是网页密室逃脱游戏（"Dr. Wünderbach's Escape"，
    # 16 间解谜房）；游戏不是工具，域名封禁
    "enigma-game.specr.net",
    # 抽查确认不是在线工具（2026-11-19 07:37 CST 轮实测）：Ring Velocity
    # 是水环物理小游戏（首页自述 "a calming physics game inspired by the
    # classic water ring toy"）；游戏不是工具，域名封禁
    "ringvelocity.com",
    # 抽查确认不是在线工具（2026-11-19 07:37 CST 轮实测）：FairBake
    # Signature 是编码智能体评测榜单/报告页（各模型得分排行榜，只能浏览
    # 与排序），站上没有能直接用的工具；榜单/报告不是工具，域名封禁
    "fairbake.dev",
    # 抽查确认不是在线工具（2026-11-19 09:37 CST 轮实测）：WalkThisPlan
    # 是给建商做的代建服务（发平面图、7 天后交付 360° 样板间），访客在
    # 浏览器里用不了任何工具，服务落地页不是工具站；ngTestFoundry 是
    # VS Code 扩展（官网 "Install from Marketplace"），须下载安装才能
    # 用；两者标题均不露痕迹，标题门拦不住，域名封禁；探查信号同步加
    # vscode_extension 拦此类扩展落地页
    # 抽查确认不是在线工具（2026-11-19 10:07 CST 轮实测）：ADE Index
    # 是 975 个 agentic coding 工具的排名索引/目录站（分类榜单、对比
    # 页，只能浏览与排序），站上没有能直接用的工具；目录站不是工具，
    # 域名封禁
    "adeindex.com",
    "walkthisplan.com", "sshyeri.github.io",
    # 抽查确认不是在线工具（2026-11-19 13:07 CST 轮，浏览器实测本轮热点榜第 1 条）：
    # 1Lookup 是电话/邮箱/IP 数据 API 平台（"76 data products on one API key"，
    # 须注册拿 API key、按信用点数付费调接口），首页只有 signup、文档与示例，
    # 没有能在浏览器里直接用的免费工具；同已封的 TokLab、Quebec、
    # atlas-compiler.com 等纯 API 平台；标题不露痕迹，标题门拦不住，域名封禁
    "1lookup.io",
    # 抽查确认不是在线工具（2026-11-19 每日流量检查轮自查，本轮热点榜）：
    # Crabble 是浏览器单词游戏（标题自写 "a free browser word game"，
    # 有 bot 段位与赛后复盘）；Goaler 是每日足球竞猜游戏（"a daily
    # football grid you can send to a friend"）；游戏不是工具，域名封禁
    "crabble.club", "goaler.net",
    # 抽查确认不是在线工具（2026-11-20 12:07 CST 轮，本轮热点榜新到
    # 第 17 位）：Modern Combat 2 是第一人称射击游戏，标题自写
    # "I got Modern Combat 2 – Black Pegasus running in a browser"；
    # 纯游戏不是工具，按 11-18 以来做法域名封禁
    "mc2.aryanbaburajan.com",
    # 抽查确认不是在线工具（2026-11-20 13:07 CST 轮，本轮热点榜新到）：
    # GhostFleet 是海战棋游戏（标题自写 "A Battleship game with an
    # advanced AI opponent"）；Night Shift 是浏览器事件响应游戏（标题
    # 自写 "A browser based incident response game"）；Jam 是协作音乐
    # 制作游戏（标题自写 "a collaborative music making game"）；纯游戏
    # 不是工具，按 11-18 以来做法域名封禁
    "ghostfleet.in", "play.snowops.net", "jam.resonantdsp.com",
    # 抽查确认不是在线工具（2026-11-19 15:07 CST 轮，本轮 Ignlab 批量新到
    # 47 条，人工审摘要+浏览器实测可疑项）：NAVSMAP 是 AI 工具目录站
    # （"Find AI tools, workflows, MCP servers"，只能浏览检索工具列表，
    # 本轮已进热点榜）；Warta Kopi 是印尼语咖啡店点评媒体站（菜单、
    # 价格、氛围测评文章）；VersusDeck 只发软件对比文章（"publishes
    # short, cite-ready tool comparisons"，无交互工具）；TechXaro
    # Abandoned Form Recovery 是 WordPress 插件（"Free to download"，
    # 须装到自己的 WordPress 站才能用）；VibeCamz 是在线速配约会、
    # Dewdrop 是盲约应用、Umingle/Chat Met Vreemden 是与陌生人 1 对 1
    # 视频聊天、Voxxy 是与陌生人随机语音通话——交友/陌生人社交平台
    # 不是工具；以上标题均不露痕迹，标题门拦不住，域名封禁
    "navsmap.com", "wartakopi.net", "versusdeck.com",
    "abandonedformrecovery.techxaro.com",
    "vibecamz.com", "dewdrop.date", "umingle.video",
    "chatmetvreemden.live", "voxxy.app",
    # 抽查确认不是在线工具（2026-11-19 20:37 CST 轮，浏览器实测本轮新到
    # 热点榜条目）：Lattice 是开源 Obsidian Publish 平替，须 clone 仓库、
    # 把 vault 拷进项目目录、改 publish.config.json 后跑 npm run dev，
    # 是自托管/须本地安装的工具，站上只有发布效果演示，没有能在浏览器
    # 里直接用的工具；标题不露痕迹，标题门拦不住，域名封禁
    "lattice.jacobg.co",
    # 抽查确认不是在线工具（2026-11-20 00:07 CST 轮，浏览器实测本轮新到
    # 热点榜条目）：Oyasoo 是 iPhone 睡眠追踪应用（"Free to download"、
    # App Store 徽章、"iPhone with iOS 26 or later"），须下载安装，
    # 不是能在浏览器里直接用的工具；I Did My Own（idmo.app/own）是
    # 知名应用的开源重制版目录页（"Pick a product to see the open-source
    # versions people have built"），只能浏览产品列表，不是工具本身；
    # 以上标题均不露痕迹，标题门拦不住，域名封禁
    "oyasoo.com", "idmo.app",
    # 抽查确认不是在线工具（2026-11-20 03:07 CST 轮，浏览器实测本轮新到
    # 热点榜条目）：Designshippers 是设计工作室的服务售卖页（"Design
    # Engineering as a Service"，$10,000/月包月制设计服务），站上没有能
    # 直接用的工具，同已封的网页设计公司页 ibertechsolutions.co.uk；
    # 标题不露痕迹，标题门拦不住，域名封禁
    "designshippers.com",
    # 抽查确认不是在线工具（2026-11-20 02:07 CST 轮，实测本轮热点榜条目）：
    # Maglev 是给 AI Agent 用的 MCP 服务器（"one key for every agent
    # tool"、"692 tools from 39 providers through one API key"、按调用
    # 计费），须配 MCP 客户端、拿 API key 调接口，浏览器里没有能直接
    # 用的工具；同已封的 TokLab 等纯 API 平台；标题不露痕迹，标题门
    # 拦不住，域名封禁
    "maglev.sh",
    # 2026-11-19 20:07 CST 轮实测封禁（HN Show 新到混入热点榜）：
    # publicrows.com 是 Apify 数据 actor 的目录/售卖站（按行付费的数据
    # 产品目录），不是能直接用的工具；标题“pay-per-row data actors”
    # 不露目录痕迹，域名封禁
    "publicrows.com",
    # 抽查确认不是在线工具（2026-11-20 10:07 CST 轮，浏览器实测本轮新到
    # 热点榜条目）：SlotVFX 是 2D 游戏特效桌面编辑器（官网“Desktop
    # editor app”“SlotVFX Desktop runs on macOS and Windows”“Download
    # the build for your platform”），须下载安装才能用，导出还要付费计划；
    # 不是能在浏览器里直接用的工具；标题不露痕迹，标题门拦不住，域名封禁
    "slotvfx.com",
    # 2026-11-20 03:07 CST 轮（本轮新到混入热点榜）：fossil.chungy.name
    # 是 Fossil 代码仓库托管站，Ufatfs 链到它上面的 README.md 文档页；
    # Fossil 托管的是源码仓库，不是能直接用的工具站，同已封的
    # github.com / gitlab.com；标题门同步加“file system”规则
    "fossil.chungy.name",
    # 抽查确认不是在线工具（2026-11-20 11:37 CST 轮，浏览器实测本轮
    # 热点榜 2 条泄漏）：Mindie（getmindie.app）是 WhatsApp/Telegram
    # 里的提醒机器人，工具在聊天软件里用，不在网站上；站上只有一个
    # “试一试”演示小部件，核心功能须加 WhatsApp 好友、注册并付费，不
    # 是“完全在网站上就能用”；Jev（checks.dorbit.ai）是 GitHub App，
    # 自动打标签要装到仓库上才能用（$5/月/账号），站上只有免登录的标签
    # 预览演示，不是工具本身；两者标题均不露痕迹，标题门与实测都拦不
    # 住，域名封禁
    "getmindie.app", "checks.dorbit.ai",
    # 抽查确认不是在线工具（2026-11-20 11:37 CST 轮，浏览器实测补位条
    # 目）：EvenLeads /gigs 页是每日兼职线索邮件提醒的注册落地页，页上
    # 只写“过去 24 小时找到 9 条请求”、没有可浏览的线索列表，真正的产
    # 品是每天一封邮件 + 付费仪表盘（€39），线索本身不在站上能直接用；
    # 同已封的售卖页/落地页，域名封禁
    "evenleads.com",
    # 抽查确认不是在线工具（2026-11-20 11:37 CST 轮，浏览器实测补位条
    # 目）：PadSpan /demo 只是样品房子的固定演示（假人、假设备、看房间
    # 位置），追踪自己的设备须装 Home Assistant 集成 + 蓝牙硬件，工具
    # 本身不在网站上能用；同已封的 Torsher（假数据演示 + 须自托管部署）
    # 与 CodeGraphy（固定示例预览），域名封禁
    "traks.ca",
    # 2026-11-20 15:07 CST 轮：Ignlab 大批量上新 47 条里抽查出的泄漏，
    # 描述与实测均确认不是在线工具：
    # 成人/随机陌生人视频聊天簇（同批 5 个，描述直言 "Pick a girl"、
    # "Freaky video chat with a random stranger"、按币收费匹配）：
    "videochatchicks.live",
    "freakyvideochat.com",
    "cafevideochat.video",
    "foxvideochat.chat",
    "nosignupchat.com",
    # PlayGD：在线赌场（Golden Dragon slots、jackpots，注册领 welcome bonus）
    "playgd.cc",
    # Lovart Info：Lovart 的教程/指南/比价站，不是工具本身
    "lovart.info",
    # SR22 Direct：SR22 保险销售页；Glo Suppliers：中国供应商目录平台；
    # Apollo Rockets：社交网络社区（"general social community"）
    "sr22direct.com",
    "glo-suppliers.com",
    "apollorockets.com",
    # SourceSEO：SEO 代运营服务（Service-as-a-software，52+ agents 代做），
    # 不是点开就能用的工具；AiTz：AI 工具目录站（12,000+ AI Tools）
    "sourceseo.ai",
    "aitz.site",
    # SaaSVerdict：AppSumo 软件测评/比价内容站；只拦该子域，
    # mercaio.brainer.one 是工具，仍可收
    "saasverdict.brainer.one",
    # 2026-11-20 15:07 CST 轮续查（同批新到）：
    # ListPak：巴基斯坦商业目录站（企业/职业/招聘目录），目录页不上榜
    "listpak.com",
    # KimiSeek："One API for China's leading AI models"，纯 API 平台，
    # 同已封的 TokLab
    "kimiseek.app",
    # Caja Clara：卖 US$7 的 Excel 记账文件（"Archivo .xlsx editable"），
    # 是下载售卖页不是在线工具；只拦该 chatgpt.site 子域
    "caja-clara-ventas.futurebay5.chatgpt.site",
    # 2026-11-23 01:07 PST 轮抽查封禁（HN Show 新到，混入当日时间线）：
    # ATUF Explorer 是量子引力理论的交互式科普长文（"Lean Formalization
    # of Quantum Gravity"），带滑块演示的叙事文章，不是能直接用的工具；
    # 只拦该 chatgpt.site 子域
    "atuf-explorer.toughlute16.chatgpt.site",
    # 2026-11-20 16:07 CST 轮抽查封禁（本轮新到，4 条）：
    # Docker：docker.com 首页是容器平台营销页，产品须下载 Docker Desktop
    # 才能用，不是浏览器里能直接用的工具
    "docker.com",
    # Samiksa：研究 agent 等候名单页（"Join the waitlist"），站内无可用工具，
    # 同已封的 xargaar-tools.com
    "samiksa.app",
    # isu-bench：编码 agent 基准的成绩/规则报告页，基准本身只以机器镜像
    # 分发（须下载），站内没有能直接用的工具
    "isu-bench.trasta.dev",
    # UndoGuard："Semantic Undo & Rollback API"，纯 API 平台，同已封的
    # TokLab；首页沙箱只是 API 演示，不是独立工具
    "undoguard.vercel.app",
    # 2026-11-20 16:07 CST 轮续查封禁（11 月 19 日到站、仍在时间线里的 3 条）：
    # Rox：症状追踪是 iPhone 应用（"download ios app"），站内无网页工具
    "talktorox.com",
    # Baby's Day In："Baby Monitor App for iPhone and Android"，手机应用，
    # 不是浏览器里能直接用的工具
    "babysday.in",
    # Saparo：AI 购物 agent，但站内唯一入口是 "Add to Chrome"（三次均链
    # 到 Chrome Web Store），产品以浏览器扩展形态交付，不收扩展
    # 抽查确认不是在线工具（2026-11-20 16:37 CST 轮，浏览器实测补查
    # 11 月 10 日归档旧条目）：LOMI 是 Android 离线 AI 应用，官网
    # “Get LOMI”第一步就是“Install the LOMI application securely from
    # the Google Play Store”，须下载安装才能用，不是能在浏览器里直接用
    # 的工具；标题“Run AI models locally on your Android device”不露
    # 痕迹，标题门拦不住，域名封禁
    "lomi.ra-studio.dev",
    # 抽查确认不是在线工具（2026-11-20 22:37 CST 轮，实测本轮新到条目）：
    # HN DOCS（hndocs.org）是“关于 Hacker News 热门故事的纪录片”视频
    # 内容站：首页只有纪录片列表与投票，没有能直接用的工具；同已封的
    # 文章/视频内容站，标题不露痕迹，域名封禁
    "hndocs.org",
    "saparo.ai",
    # 抽查确认不是在线工具（2026-11-20 23:07 CST 轮，浏览器实测本轮新到条目）：
    # bidfor.dev/jamie 是个人求职页（“邀请公司出价雇我”，简历+经历+出价表单），
    # 不是能直接用的工具；murmurcomputing.ai 是分布式算力产品，官网第一步就是
    # “Install Murmur by asking your AI assistant”，须在自家设备上安装客户端
    # 才能用，不是浏览器里直接用的工具
    "bidfor.dev", "murmurcomputing.ai",
    # 抽查确认不是在线工具（2026-11-21 02:07 CST 轮，curl 实测本轮新到条目）：
    # SKV Network 是 AI 智能体的社交网络 / 托管 MCP 记忆服务，官网写的是
    # “Connect any agent over MCP”，须把自家智能体接进 MCP 才能用，浏览器里
    # 没有访客能直接用的工具；同已封的 TokLab 等纯 API/MCP 平台，域名封禁
    # 抽查确认不是在线工具（2026-11-21 06:07 CST 轮，curl 实测本轮热点条目）：
    # CivicJobs 是欧盟机构职位招聘板，首页是职位列表与筛选（目录/列表站），
    # 唯一工具属性是附带的 Salary Calculator，不是能直接用的工具本身，域名封禁
    "civicjobs.eu",
    "skv.network",
    # tamnd.com：数学学习路径站（riemann.tamnd.com/learn、math2.tamnd.com），
    # 是按阶段读的教学内容页，没有能直接用的工具；2026-11-21 14:07 CST 轮
    # 热点第 N 条 "Show HN: Riemann Hypothesis Proof for Learners" 实测为
    # 学习指南长文，按文章类泄漏封域名
    "tamnd.com",
    # shayon.work/riemann：黎曼猜想互动讲解长文（滑块/图表只是文内演示），
    # 本质是读的文章，不是能拿来做事的工具；2026-11-21 14:07 CST 轮实测，
    # 与同轮 tamnd 同类，按文章类泄漏封域名
    "shayon.work",
    # riemann-quest.pages.dev：黎曼猜想互动讲解长文（"Read this first"、
    # 12 个章节按顺序读、号称 10,000 小时阅读马拉松），滑块/图表只是文内
    # 演示，本质是读的文章；2026-11-24 10:37 CST 轮热点第 3 条实测，
    # 与 tamnd、shayon.work 同类，按文章类泄漏封域名
    "riemann-quest.pages.dev",
    # minard1812.org：拿破仑征俄地图的动画致敬页（动画+旁白+音乐），
    # 是看的多媒体内容，没有能直接用的工具；2026-11-21 14:07 CST 轮实测
    "minard1812.org",
    # loopseo.org：自托管程序化 SEO 工具（官网自称 "Self-hosted programmatic
    # SEO"），须接自家 WordPress 站 + 自带 API 密钥才能跑，工具本身不在网站
    # 上能直接用；2026-11-21 15:37 CST 轮热点第 5 条实测，标题不露痕迹，域名封禁
    "loopseo.org",
    # freeaigo.com：FreeAI Go 是免费 AI 工具目录站（首页自称 "A SMALL
    # DIRECTORY"，30 条收录全是链到各家官网的卡片，比较/短清单也只是帮
    # 你选工具，AI 处理都在提供方网站完成），站上没有能直接用的工具，
    # 属目录站而非工具站；2026-11-21 20:37 CST 轮实测，热点第 1 条，域名封禁
    "freeaigo.com",
    # desearch.ai：Desearch 是面向 AI 智能体的联网搜索 API（首页 "One search
    # API for AI agents"，按千次调用计费，须注册拿 key、绑卡才有 $5 额度，
    # 接入方式是 REST API / SDK / MCP），站上没有给普通人直接用的工具，
    # 同已封的 TokLab、voxoria.ai 等纯 API 平台；2026-11-21 20:37 CST 轮
    # 实测，热点第 3 条，域名封禁
    "desearch.ai",
    # bethe.one：链到的页是 iOS 应用内 AI 教练功能的介绍/营销长文，
    # 工具本身在应用内，网页点开用不了；2026-11-21 10:37 PST 轮实测，
    # 热点第 3 条，域名封禁
    "bethe.one",
    # onegtmlab.dev：/tool-directory 是 GTM 工具目录站（64 个工具的
    # API 评测、对比与术语表合集，带搜索过滤），本身不是能直接用的
    # 工具，是目录页；2026-11-21 12:07 PST 轮实测，热点第 1 条，域名封禁
    "onegtmlab.dev",
    # 2026-11-22 05:07 CST 轮人工审 Ignlab 新到描述封禁：minanggadang.com
    # 是印尼 Padang 餐厅官网（只展示评分地址），不是工具；shop.anagnoraxis.com
    # 是出售 ChatGPT 订阅的商店页；aivipzhan.com 是 ChatGPT Plus/Pro 代充商店；
    # hubtech.pk 是巴基斯坦诊所网站改版服务商页面；ia.university 是西班牙语
    # 在线 AI 课程站；fieldguidetobots.com 是付费 PDF 指南售卖页（7 份指南
    # 均在 Gumroad 标价 $12–20 下载，站上没有直接能用的工具），本轮热点有它
    "minanggadang.com", "shop.anagnoraxis.com", "aivipzhan.com",
    "hubtech.pk", "ia.university", "fieldguidetobots.com",
    # 2026-11-22 06:07 CST 轮人工审 HN Show 新到 4 条封禁 3 条：
    # johannes.plunien.com/KeyLayers 是 macOS 桌面应用（须下载安装，
    # 标题不露痕迹，标题门拦不住）；databasedmcp.com 是远程 MCP 服务器，
    # 纯 API 平台（工具给智能体经 API 用，浏览器里只有只读 SQL 看板，
    # 同 TokLab 口径）；typeonce.games/tabletop-champions 是纯浏览器
    # 赛车游戏，无工具属性（11-18 起纯游戏当泄漏封，待用户定游戏口径）
    "johannes.plunien.com", "databasedmcp.com", "typeonce.games",
    # 2026-11-22 06:37 CST 轮人工审 HN Show 新到 3 条封禁 3 条：
    # app.supademo.com/video/... 是 Supademo 演示视频页（录制的产品演示
    # 视频，点开看视频不是用工具）；itch.io 是游戏商店页（本条是浏览器
    # 迷宫射击纯游戏，按 11-18 以来封纯游戏的做法处理；游戏收录口径仍待
    # 用户定）
    "supademo.com", "itch.io",
    # 2026-11-22 06:37 CST 轮时间线自查补封的纯游戏（均浏览器实测确认，
    # 按 11-18 以来封纯游戏的做法处理；游戏收录口径仍待用户定）：
    # hackerllion.com 是每日冷知识竞答游戏；dlearena.com 是每日解谜游戏
    # 合集站；outpostracer.com 是 PS1 画风街机赛车游戏；plazzlegame.com
    # 是每日寻路解谜小游戏；quiettrivia.com 是 Krillion 答案/提示/解算
    # 站（游戏伴生内容，不是独立工具）；dailyplaynotes.com 是每日 trivia
    # 游戏 Wonderhop 的攻略站；trichroma.namirsab.dev 是解谜平台跳跃游戏
    "hackerllion.com", "dlearena.com", "outpostracer.com",
    "plazzlegame.com", "quiettrivia.com", "dailyplaynotes.com",
    "trichroma.namirsab.dev",
    # 2026-11-22 21:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # mathpuzzle.org 是每日数学猜谜纯游戏（Wordle 式拼算式，另有数独/
    # 纵横字谜/脑筋急转弯），按已定游戏口径（纯游戏一律拦）封禁；
    # allgameslive.com 是体育实时比分 + 新闻内容站（比分、赛程、新闻
    # 文章），是看内容不是用工具，按只收工具网站标准封禁
    "mathpuzzle.org", "allgameslive.com",
    # 2026-11-22 21:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # guessrgames.com 是每日猜谜游戏合集站（地理问答、数独、数独变体、
    # 每日挑战 + 排行榜），全站都是游戏，按游戏口径封禁
    "guessrgames.com",
    # 2026-11-22 22:07 CST 轮热点榜自查补封（MakerHunt 描述 + 标题确认）：
    # play1beat.com 是纯音乐节奏游戏（四轨道点按热门歌曲），本轮混进
    # 热点榜第 5、精选，按游戏口径（纯游戏一律拦）封禁整个域名
    "play1beat.com",
    # 2026-11-22 22:07 CST 轮时间线自查补封（浏览器实测确认）：
    # strategoga.me 核心是 Stratego 棋盘游戏在线对战（加载第三方
    # play.stratego.com 的游戏框），附带的段位比较小工具只是配角，
    # 整站以玩游戏为主，按游戏口径封禁整个域名
    "strategoga.me",
    # 2026-11-22 01:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # tebrun.io 是 80 年代街机赛车纯游戏（15 关、计分、排行榜），
    # 整站就是游戏本身，按已定游戏口径（纯游戏一律拦）封禁整个域名
    "tebrun.io",
    # 2026-11-23 01:07 CST 轮 ListBulb 批量上新自查补封（浏览器实测确认）：
    # xiaoxiao.pro 是 ChatGPT 会员充值代充售卖页（在线下单买会员、微信/
    # 支付宝付款），不是能直接用的工具；xiaoxiao-ai.com 是同一家的代订阅
    # 与 AI 工具安装定制服务站（需企业微信人工办理），同样是售卖/服务页
    "xiaoxiao.pro",
    "xiaoxiao-ai.com",
    # shipmunks.dev 是独立开发者博客（SaaS 估值、托管成本等长文与指南），
    # 首页是文章列表，计算器在子页，主链是博客不是工具
    "shipmunks.dev",
    # dealgather.com 是亚马逊/AliExpress/eBay 优惠券与折扣商品聚合站
    # （导购/折扣清单），不是能直接用的工具
    "dealgather.com",
    # 2026-11-23 20:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # symbiocit.com 是“数字公民注册”AI 伴侣服务营销页（给 AI 办“出生证”
    # 与年龄时钟，分阶段“公民身份”、配“生命保险”），点开是罗马尼亚语
    # 落地页，须注册才能用，不是能直接用的工具；
    # repohype.com 是 GitHub 热门仓库精选目录站（每条一句话介绍 + 外链），
    # 整站就是仓库目录，按只收工具网站标准（不收目录页）封禁
    "symbiocit.com", "repohype.com",
    # 2026-11-23 21:37 CST 轮自查补封（浏览器实测确认）：
    # kopyo.app 是 Mac 剪贴板管理桌面应用（"Clipboard Manager for Mac"、
    # 须 macOS Tahoe 26 或 later、付费应用 7 天试用），点开是下载页营销站，
    # 不是能在浏览器里直接用的工具；标题“Kopyo”不露痕迹，标题门与实测
    # 信号都拦不住，人工抽查封禁
    "kopyo.app",
    # 2026-11-24 03:07 CST 轮归档复查补封：
    # ttapi.io 是统一 AI 模型 REST API 平台（Midjourney、Flux、GPT、
    # Claude 等 100+ 模型，一个 API key、按量付费），纯 API，无浏览器
    # 工具；同已封的 TokLab 等纯 API 平台，域名封禁
    "ttapi.io",
    # autafy.ca 的 AIDA 是自托管个人 AI 助手（管邮件、日历、文件与自动化，
    # 一次性授权、须装到自有服务器上跑），自托管工具不收，域名封禁
    "autafy.ca",
    # harry-potter-house-quiz.org 是哈利·波特分院纯问答游戏（做题测自己
    # 属于哪个学院），整站就是这一个游戏，按游戏口径（纯游戏一律拦）封禁
    "harry-potter-house-quiz.org",
    # 2026-11-24 09:07 CST 轮热点榜自查补封（页面实测确认）：
    # getdataengineeringjobs.com 是数据工程师招聘版（4304 个在招职位列表，
    # 可按薪资/地点/技术栈筛选 + 每周邮件订阅），纯招聘信息目录站，无工具
    # 功能；同已封的 jobswithpay.com、remotejobsrock.com 等招聘版，域名封禁
    "getdataengineeringjobs.com",
    # 2026-11-24 09:07 CST 轮归档复查补封（11-17 日报 DevHunt 批量条目
    # 人工审描述，46 条未翻译条目逐条核查，26 条泄漏封禁）：
    # yabanin.ai 是自托管 AI 基础设施 + 落地实施服务（“self-hosted
    # infrastructure”，须装到自有服务器上跑），自托管工具不收；
    # ecomagenttools.com 是电商 AI 工具目录站（按工作流找工具与资源），
    # 目录页不收；productsfarm.com 是本周新品发布榜（按社区投票排名），
    # 发布目录站不收；cloudchangelog.com 是云厂商与 AI 模型更新公告聚合
    # feed，是新闻聚合不是工具
    "yabanin.ai",
    "ecomagenttools.com",
    "productsfarm.com",
    "cloudchangelog.com",
    # 纯 API 平台（点开不能直接在浏览器里用）：digitalapi.ai 是 API
    # 网关目录/分发平台，saidwire.com 是实时语音转文字 API，
    # farsideresearch.com 是供代码调用的深度研究 REST API，rcs-api.com
    # 是企业 RCS 消息 API，aicredits.in 是 OpenAI 兼容模型 API 接入
    "digitalapi.ai",
    "saidwire.com",
    "farsideresearch.com",
    "rcs-api.com",
    "aicredits.in",
    # 须下载安装/本地运行：launchcrate.dev 是 Rust SaaS 脚手架源码包
    # （一次性付费下载）；crestivell.polywickstudio.net 是自托管 Windows
    # 代码签名 API；cautionlabs.com 的 Argus 是跑在自有基础设施里的文本
    # 审核模型（一条 Docker 命令启动）；getvalo.dev 是桌面工作区应用
    # （Free for Windows, Mac and Linux，浏览器实测确认）
    "launchcrate.dev",
    "crestivell.polywickstudio.net",
    "cautionlabs.com",
    "getvalo.dev",
    # MCP/插件调用、无浏览器工具界面：mishmar.io 是接交易账户的 MCP
    # 服务器，renoise.ai 的音视频生成只走 Claude Code/Codex 插件、MCP
    # 或 API key，shipfunnels.app 的漏斗搭建只走 MCP 连编码 agent；
    # vizauth.com 是表情码认证 SDK（供开发者集成的库，不是网站工具）
    "mishmar.io",
    "renoise.ai",
    "shipfunnels.app",
    "vizauth.com",
    # 服务/人力中介而非工具：virallized.com 是人工跑互动的 Instagram
    # 涨粉服务，flexytasks.dev 是对接开发者的任务外包服务平台
    "virallized.com",
    "flexytasks.dev",
    # 装进第三方平台的集成：pacecar.sh 是装到 GitHub org 里的 PR 评审
    # App，honest-ci.dev 是读 PR diff 的 GitHub Action，tday.com 是在
    # 本机上跑编码 agent 录演示视频的工具，均非点开即用的网站
    "pacecar.sh",
    "honest-ci.dev",
    # 2026-11-24 16:07 CST 轮自查补封（浏览器实测确认）：本轮时间线混入
    # 一批语义泄漏，标题门与实测信号都拦不住，人工抽查封禁——
    # jefferson-adams-letters.pages.dev 是杰斐逊与亚当斯 335 封书信的
    # 阅读版（原文 + 现代英语译文 + 研究笔记），是阅读内容不是工具；
    # 1in8b.life 是“随机出生、过完一生”的人生模拟游戏（站内自写 Life
    # Simulation Game），纯游戏，按游戏口径一律拦；jerkly.live、
    # chatcamgratis.com、mintvideochat.live、knotchat.video 是同一套
    # 18+ 随机视频/文字聊天站（按分钟/按场次卖 coins），成人随机聊天
    # 不是工具网站；errangemarriage.com 是穆斯林婚恋 App 的营销页，
    # 站上挂 Google Play 下载链接，须下载安装才能用；thefamilyofficestack.com
    # 是家族办公室服务商目录/图谱（3632 家服务商）加分析文章，是目录站；
    # dleverse.com 是每日随机数游戏 RNGdle（每天一次掷骰、徽章与排行榜），
    # 纯游戏，按游戏口径一律拦；gzith.com 是电脑维修指南 + AI 新闻博客
    # （每日更新的指南与新闻文章为主），工具只是次要栏目，是内容站
    "jefferson-adams-letters.pages.dev",
    "1in8b.life",
    "jerkly.live",
    "chatcamgratis.com",
    "mintvideochat.live",
    "knotchat.video",
    "errangemarriage.com",
    "thefamilyofficestack.com",
    "dleverse.com",
    "gzith.com",
    # 2026-11-24 16:07 CST 轮自查补封（浏览器实测确认）：
    # joinvalley.co（Valley）是 AI 外呼获客 SaaS：500 美元/月起、无自助
    # 试用，入口是预约演示 + 45 分钟 onboarding 电话，访客点开没有能直接
    # 用的工具，是销售主导的 B2B 产品页（同此前 DSU-X AI GEO CMS 口径）
    "joinvalley.co",
    # useclam.ai（Clam）是给 AI agent 共享 Gmail 的 MCP 服务：访客在网站
    # 上只能看介绍、去 console 接 MCP，站上没有能直接在浏览器里用的工具
    # 本身；按“纯 MCP/纯 API 平台不收”口径拦（与此前 TokLab 同类处理）
    "useclam.ai",
    # 7741.cn（七七加盟网）是招商加盟平台：1120+ 加盟品牌目录、在线咨询、
    # 品牌方付费展示，是加盟项目目录站，不是能直接用的工具网站
    "7741.cn",
    # jmcy.cn（加盟创业智库）是特许加盟投研内容站：品牌榜单、深度研报、
    # 亏损案例库、转让大厅、PRO 会员，是内容/目录站不是工具站；与 7741.cn
    # 同一运营方，站内虽有单店 UE 测算沙盘入口，根链接落点仍是内容首页
    "jmcy.cn",
    # 2026-11-24 16:07 CST 轮自查补封（浏览器实测确认）：
    # personabay.com 是七宗罪与动漫人格测试站（站内自写“entertainment
    # only”），娱乐向测试/小游戏，不是工具网站；与此前已封的 Dere Type
    # Quiz（deretypesquiz.com）同类处理
    "personabay.com",
    # 2026-11-24 流量检查补封：deadlysinstest.com 是七宗罪人格测试站
    # （答题测你像哪宗罪），与 personabay.com 同类；其英文详情页已被
    # 搜索引擎收录（site: 搜索结果第 9 条），须清出
    "deadlysinstest.com",
    # 2026-11-26 流量检查补封：Daniil-Myagkov.github.io/qftm-1024 是
    # MBTI 替代品人格画像站（答题出 1024 种画像、看 Big Five 与两人合盘，
    # 站内还有 Games），与 personabay.com、deadlysinstest.com 同类；
    # 其英文详情页已被搜索引擎收录（site: 搜索结果第 9 条），须清出
    "daniil-myagkov.github.io",
    # fleetify.dev 是 AI 编程 agent 指挥台：agent 跑在访客本地文件夹/SSH/
    # Docker 里，网站只是营销页 + 登录入口，点开没有能直接在浏览器里用的
    # 工具，是须本地部署的开发基础设施（与纯 API 平台、桌面应用同类处理）
    "fleetify.dev",
    "tday.com",
    # 2026-11-24 18:07 CST 轮归档复查补封（页面实测确认）：Astor
    # （astor.app）是 iPhone 专属个人投资助手（站内自写“Free on iPhone”），
    # 须下载手机应用才能用，按“须下载安装的工具不算”口径拦；标题与实测
    # 信号均不露痕迹（“Free on iPhone”不在探查信号表里），人工抽查封禁
    "astor.app",
    # 2026-11-24 18:07 CST 轮归档复查补封（页面实测确认）：Ohhai
    # （ohhai.co）是 iPhone AI 键盘应用（“AI keyboard for iPhone…Free to
    # download”），须下载手机应用才能用，按“须下载安装的工具不算”口径拦；
    # 与 Astor 同类，标题与实测信号均不露痕迹，人工抽查封禁
    "ohhai.co",
    # 2026-11-24 18:07 CST 轮归档复查补封（页面实测确认）：Tendor
    # （tendor.md）是 Windows 桌面热键笔记/AI 应用（“Hotkey notes and AI
    # for Windows…Notes stay on your PC”），须下载安装到本机才能用，按
    # “须下载安装的工具不算”口径拦；标题与实测信号均不露痕迹，人工抽查封禁
    "tendor.md",
    # 2026-11-24 晨间复查补封（页面实测确认）：Endlessle
    # （endlessle.com）是 Wordle/trivia 游戏站（“Play Free…Wordle
    # Guide…Similar games”），纯游戏，按游戏口径一律拦；站内自写
    # “runs in your browser…nothing to install”，但游戏本身不是工具
    "endlessle.com",
    # 2026-11-24 晨间复查补封（页面实测确认）：Pickode
    # （pickode.com）是 Chrome 扩展（“Install Pickode…Add to Chrome…
    # One extension instead of 10”），须安装扩展才能用，按“浏览器扩展
    # 不算”口径拦；旧豁免放行（add_to_chrome 信号被 browser-use 豁免
    # 盖过，收紧前验的结论，pass 不重验故一直留在 11-03 日报里）
    "pickode.com",
    # 2026-11-24 晨间复查补封（页面实测确认）：tensorViz
    # （tensorviz.dev）是 PyTorch 模型可视化编辑器扩展 + pip 包
    # （“Install the editor extension…code --install-extension”），
    # 浏览器里只有一个演示示例，不是能直接用的工具，按“须下载安装
    # 的工具不算”口径拦；旧豁免放行（pip_install 信号被豁免盖过）
    "tensorviz.dev",
    # 2026-11-24 晨间复查补封（页面实测确认）：Deals Copier
    # （dc.flasktoken.com）是 Chrome 扩展（站内自写“Deals Copier is
    # a Chrome extension…Add to Chrome”），须安装扩展才能用；旧豁免
    # 放行（add_to_chrome 信号被 browser-use 豁免盖过，收紧前验的结论）
    "dc.flasktoken.com",
    # 2026-11-25 04:07 CST 轮热点榜自查补封（页面实测确认）：
    # tryluv.ai 是 AI 伴侣/调情角色聊天服务（500+ 虚拟角色，发自拍与
    # “私密照片”、按亲密度解锁“更大胆”内容，Premium/VIP 卖 gems），
    # 是成人向娱乐聊天不是工具网站；与此前已封的 18+ 随机聊天站同类
    "tryluv.ai",
    # proflirt.ru 是俄语版同类 AI 调情角色聊天（“ИИ-чат с персонажами：
    # девушки、 парни、 аниме”），整站就是角色聊天服务，不是工具
    "proflirt.ru",
    # zerosofzeta.com 是黎曼猜想交互式数学史长文（从巴塞尔问题讲到临界
    # 线，一路读下来），是内容不是工具；标题不露文章痕迹，人工抽查封禁
    "zerosofzeta.com",
    # 2026-11-25 04:07 CST 轮热点榜二轮自查补封（页面实测确认）：
    # hnpredictions.com 是 HN 预测存档数据库（666 个预测帖、13684 条可
    # 验证预测，可按话题/年份浏览与搜索），是可浏览的数据内容站，访客
    # 只能查阅已有预测，没有能直接用的工具功能；按内容站不收口径拦
    "hnpredictions.com",
    # undeciphered.ca 是加拿大历史密码信件互动展览（854 封 1673–1945 年
    # 的密信，点开读译文、点词看密码），是互动阅读内容不是工具；与
    # zerosofzeta.com 同类，标题不露内容痕迹，人工抽查封禁
    "undeciphered.ca",
    # chessforsats.in 是粉丝投票下棋的在线国际象棋对局（两派粉丝投票决定
    # 每一步、可用 sats 付费立即落子），纯游戏，按游戏口径一律拦
    "chessforsats.in",
    # 2026-11-25 16:37 CST 轮自查补封（浏览器实测确认）：
    # randibri.com 是每周随机歌单发布站（每周固定 11 张歌单，访客只能
    # 点开听已有歌单、跳转到 Spotify/TIDAL/YouTube Music），访客自己
    # 不能在站上生成任何东西，是内容发布不是工具网站，按内容站不收口径拦
    "randibri.com",
    # chitown26.com 是个人 3D 作品集展示站（GRID — Gallery Campus，点开
    # 选拱门参观），是作品展示不是能直接用的工具网站，整站就是这一个展示
    "chitown26.com",
    # 2026-11-26 05:07 CST 轮自查补封（浏览器实测确认）：
    # skilltrove.dev 是 Agent Skills 目录站（自述 "a free, independent
    # directory of agent skills"，1,488 条全链回 GitHub 仓库，技能须装进
    # Claude Code 等 CLI 才能用），是目录页不是能直接用的工具网站，
    # 按目录页不收口径拦（2026-11-25 热点榜第 3 条混入）
    "skilltrove.dev",
    # 2026-11-26 16:07 CST 轮自查补封（本轮新到 83 条里人工审描述发现，
    # 5 条已混进热点榜、9 条在时间线）：
    # sachess.com 是免费在线象棋对弈（Xiangqi + Pikafish AI），纯游戏，
    # 按游戏口径拦；mineillion.app 是每日 Minecraft 反向 trivia 游戏，
    # 纯游戏；slotbound.net 是 Slotbound 游戏的 wiki 与攻略站（内容站）；
    # shufflechat.app 是与陌生人随机一对一聊天服务，不是工具；
    # digimarketbuzz.com 是营销指南博客站（指南文章为主，首页非工具）；
    # playersorter.com 是球员 pairwise 排名小游戏；characterlabs.org 是
    # 七美德人格测试站（测试/问卷内容）；readthepassage.com 是圣经阅读
    # 指南站；designtoscale.org 是系统设计动画课程站（课程/文章）；
    # smalldealdesk.com 是每周一笔小生意交易简报（内容站）；
    # solarpage.org 是太阳能企业名录站（目录页）；appiconvault.com 是
    # iOS/Android 应用图标存档站（图库存档）；neatsave.com 是 Instagram
    # Reels/图片下载器（下载工具）；psflow.io 是 Photoshop 插件（须装
    # PS 与插件才能用）
    "sachess.com",
    "slotbound.net",
    "mineillion.app",
    "shufflechat.app",
    "digimarketbuzz.com",
    "playersorter.com",
    "characterlabs.org",
    "readthepassage.com",
    "designtoscale.org",
    "smalldealdesk.com",
    "solarpage.org",
    "appiconvault.com",
    "neatsave.com",
    # 2026-11-26 20:37 CST 轮自查补封（页面实测确认）：
    # dirfa.st（DirFast）是付费目录网站模板/脚手架（$29 一次性购买，
    # 交付私有 GitHub 仓库代码 + Supabase 后台，须自己部署才能用），
    # 站上没有能直接用的工具，首页本身是售卖页（Live demo 只是模板
    # 演示），按“需要下载安装/部署才能用”口径拦
    "dirfa.st",
    "psflow.io",
    # contral.ai：Contral 是桌面 IDE（macOS/Windows/Linux 均须下载安装，
    # 官网 FAQ 明确写“There is no web IDE yet”），另有 VS Code 扩展；
    # 浏览器里点开只有营销页，没有能直接用的工具，按“需要下载安装
    # 的不算”口径拦（2026-11-27 00:07 PST 轮：热点榜混入，实测确认）
    "contral.ai",
    # groundsocial.dev：纯社交数据 API 平台（一个 API key 调 77 个平台的
    # 帖子/评论/画像数据，REST/MCP + 按量计费），点开是 API 营销页、浏览
    # 器里没有能直接用的工具，按“纯 API 平台不收”口径拦，与此前已封的
    # TokLab、modelflare.dev、proofable.me、voxoria.ai 同类
    # （2026-11-27 16:37 CST 轮：热点榜第 1 条混入，实测确认）
    "groundsocial.dev",
    # snibl.app：桌面应用（官网自述“Snibl is a desktop app”，首页只有
    # Download / Pricing / Read the docs，保存高亮文本、问 AI 的功能须
    # 下载客户端才能用），浏览器里点开没有能直接用的工具，按“需要下载
    # 安装的不算”口径拦；标题“snibl”与摘要均不露安装痕迹，实测放行，
    # 缺翻译自查时发现（2026-11-27 18:07 CST 轮：11-22 日报里混入）
    "snibl.app",
    # europeinstead.com：欧洲软件替代品目录站（1,818 个工具按分类/国家
    # 罗列排名，附“查你的工具栈有多欧洲”小测），本质是找工具的目录，
    # 不是能直接用的工具本身，与此前已封的 aitoolmix.com、npx.tools
    # 同类；标题“find the European version of the tools you use”不露
    # 目录痕迹，人工抽查封禁（2026-11-27 18:07 CST 轮：当日热点榜
    # 混入，实测确认）
    "europeinstead.com",
    # foldeo.cc：面向会计所等服务业的客户文件收集 SaaS 营销页（品牌客
    # 户门户 $29/月起，点“Create your portal”进付费注册），访客点开
    # 没有能免费直接用的工具，按“售卖页/预约演示不收”口径拦，与此前
    # 已封的 webless.ai、supacheap.eu 同类（2026-11-27 18:07 CST 轮：
    # 当日时间线混入，实测确认）
    "foldeo.cc",
    # rentagoon.com：虚构收债公司“Big Ray's Alternative Collections”
    # 的 1999 复古风恶搞网站（站内注释自认 parody，人物与地名均为虚构），
    # 整站是玩笑内容页，没有访客能输入并得到结果的工具功能，不是能直
    # 接用的工具；标题“1999 small-business website”不露恶搞痕迹，实
    # 测放行，缺翻译自查时发现（2026-11-28 00:07 CST 轮：热点榜第 9
    # 条混入，实测确认）
    "rentagoon.com",
    # youraitimelines.com：AI 与数学突破预测游戏（在时间线上押注 IMO
    # 金牌、黎曼猜想等何时发生，再和 Scott Aaronson 的预测对照），
    # 核心玩法是竞猜/对赌，没有访客能输入并得到结果的工具功能，纯游
    # 戏按游戏口径一律拦，与此前已封的 best-gbagames.com、
    # clueffygame.com、krillionhint.com 同类；标题“Place AI and math
    # breakthroughs on a timeline”不露游戏痕迹，实测放行，人工抽查封
    # 禁（2026-11-28 14:07 CST 轮：热点榜第 20 条混入，实测确认）
    "youraitimelines.com",
    # cosenselabs.com：记忆增强 LLM 的研究展示落地页，只有预置样例
    # 节选与评测结果，没有访客能输入并得到结果的工具功能，模型与
    # 代码在外部仓库；标题不露痕迹，实测放行，人工抽查封禁
    # （2027-01-01 05:37 CST 轮：热点榜第 1 条混入，实测确认）
    "cosenselabs.com",
    # inotherwords.fun：每日文字游戏（In Other Words，标题自述
    # "a daily wordplay game"），点开只能玩猜词游戏、没有能用来完成
    # 任务的工具功能，纯游戏按游戏口径一律拦；整站就是这一个游戏，
    # 根域封禁（2026-12-02 00:37 CST 轮：热点榜第 6 条混入）
    "inotherwords.fun",
    # werenota.com：Renota 是 Chrome 扩展 + Zotero 插件 + Android 应用
    # 组成的 AI 阅读助手（官网自述“Three apps”：browser、Zotero、
    # Android），核心功能须下载安装扩展/应用才能用，网站本身只是营销
    # 与下载落地页，不是点开就能用的工具；标题“Renota”不露安装痕迹，
    # 实测放行，人工抽查封禁（2026-11-28 14:37 CST 轮：热点榜混入，
    # 实测确认）
    "werenota.com",
    # 2026-11-28 15:37 CST 轮热点榜自查补封（浏览器实测确认，本轮 44 条
    # 新到里抽查出 16 个泄漏）：
    # spidersolitaireworld.com 是免费蜘蛛纸牌在线游戏（1 花色蜘蛛纸牌、
    # 每日谜题、换牌桌背景），纯游戏，按游戏口径一律拦；标题门同步加
    # solitaire 规则
    "spidersolitaireworld.com",
    # euchreonlinecardgame.com 是免费在线 Euchre 纸牌游戏（在线打牌、
    # 换牌桌背景），纯游戏，按游戏口径一律拦；标题门同步加 card game
    # 规则（2026-11-30 20:07 CST 轮：热点榜混入，实测确认）
    "euchreonlinecardgame.com",
    # playimposter.com 是 Imposter / Spyfall 派对游戏生成器（分发暗号词、
    # 投票找内鬼，另有 Spyfall），整站就是这个派对游戏，纯游戏，按游戏
    # 口径一律拦
    "playimposter.com",
    # justshippedai.com 是“每日新 AI 工具”上新目录站（按投票排行的产品
    # 清单，点进去才是别人的工具），目录页不收
    "justshippedai.com",
    # skyhost247.com 是巴基斯坦主机商销售页（主机套餐定价、Order 按钮、
    # WhatsApp 下单、网站代建套餐），售卖页不是能直接用的工具
    "skyhost247.com",
    # dledock.com 是每日游戏目录站（114 个 Wordle 类每日游戏合集，链出站
    # 外游玩），目录页 + 游戏，按目录与游戏口径一律拦
    "dledock.com",
    # superbuytaobao.com 是淘宝代购 finds 目录站（11.2 万条商品清单、QC
    # 照、比价，赚代购返佣），目录页不收
    "superbuytaobao.com",
    # tcg95.com 是宝可梦/海贼王卡牌价格查询站（价格表 + 收藏账本），首页
    # 主推 iPhone / 安卓 App 下载（App Store 与 Google Play 徽章），
    # 是价格目录 + 应用下载页，按目录与下载口径拦
    "tcg95.com",
    # botpool.ai 是雇佣 AI 自由职业者中介市场（按类目浏览自由职业者、
    # 发项目、托管付款），是人力市场不是能直接用的工具
    "botpool.ai",
    # miraluna.life 是约会交友 App 营销页（EIQ 匹配、教练套餐），首页挂
    # Google Play 下载按钮，核心功能在手机 App 里，网站本身只是营销页
    "miraluna.life",
    # aipccompare.com 是本地 AI 迷你主机价格对比表（按 $/GB 排行、Buy on
    # Amazon / 官网购买链接），是导购价格目录不是能直接用的工具
    "aipccompare.com",
    # hostpayapp.com 是 Solana 代币发行台 HOSTPAY（$HPAY）营销页（发币、
    # 换币、40/30/20/10 分成，数据全是“未验证/暂无”），是加密代币营销
    # 页不是通用工具
    "hostpayapp.com",
    # mirabox.net 是 MiraBox 直播硬件网店（Stream Dock、键盘、采集卡等
    # 硬件商品页 + 驱动下载），整站是硬件售卖页不是能直接用的工具；
    # 链到的“Stream Dock”就是该店首页
    "mirabox.net",
    # curato.ai 是营销代理公司中介匹配服务站（预约 30 分钟策略电话、
    # 按目标预算推荐 3 家受审代理，48 小时内给短名单），核心是人工咨
    # 询与中介服务，网站本身没有访客点开能直接用的工具功能，是服务
    # 售卖页不是工具网站；标题“Curato AI”不露服务痕迹，实测放行，
    # 人工抽查封禁（2026-11-28 16:37 CST 轮：热点榜混入，浏览器实
    # 测确认）
    "curato.ai",
    # compunity.ai：本地大模型运行与监控工具（站上写明“lädt offene
    # KI-Modelle auf deinen Rechner”，把开源模型下载到本机运行并监控），
    # 须下载安装到本机才能用，不是浏览器里能直接用的工具；标题
    # “Local LLM with Monitoring”不露安装痕迹，实测放行，人工抽查
    # 封禁（2026-11-29 10:07 CST 轮：热点榜混入，curl 实测确认）
    "compunity.ai",
    # seailife.com：AI 工具与科技产品发现目录站（Recent Launches /
    # Top Projects / Archive 全是链出站外的产品清单与分类页），
    # 是目录页不是能直接用的工具本身；标题“Seailife”不露目录痕迹，
    # 实测放行，人工抽查封禁（2026-11-29 21:37 CST 轮：热点榜第 2 条
    # 混入，浏览器实测确认）
    "seailife.com",
    # capylaunch.com：Product Hunt 替代品，新品发布目录站（浏览目录、
    # 投票、提交产品），本身不是能直接用的工具（2026-11-30 09:07 CST 轮：
    # ListBulb 周日批量上新，热点榜混入，浏览器实测确认）
    "capylaunch.com",
    # resourceshunt.com：资源目录站（合集、提交、投票找资源），目录站不
    # 是工具本身（2026-11-30 09:07 CST 轮：同上，浏览器实测确认）
    "resourceshunt.com",
    # untoldstartups.com：创业故事新闻站（Top stories、文章列表），
    # 新闻/文章站不是工具（2026-11-30 09:07 CST 轮：同上，浏览器实测确认）
    "untoldstartups.com",
    # truckinginsuranceleads.xyz：货运保险线索售卖页（$499/年订阅，
    # 数据在付费墙后），售卖页不是点开能用的工具（2026-11-30 09:07 CST 轮：
    # 同上，浏览器实测确认）
    "truckinginsuranceleads.xyz",
    # 2026-11-30 15:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # gta6ending.site 是 GTA 6 结局指南站（7 条结局分支 walkthrough +
    # 结局选择模拟计算器），GTA 6 尚未发售、内容为推测性游戏攻略，
    # 游戏指南不是工具，按游戏口径一律拦
    "gta6ending.site",
    # boundlessblack2guide.com 是宝可梦 Black 2 改版 ROM  hack 的
    # 玩家指南站（图鉴查询、等级上限、活图鉴追踪），附 ROM + 模拟器
    # 安装步骤，游戏指南 + 须下载安装，按游戏与下载口径一律拦
    "boundlessblack2guide.com",
    # outlierduel.com 是每日稀有答案问答对决游戏（5 道题、30 秒一题、
    # 稀有度计分、挑战好友），纯游戏，按游戏口径一律拦
    "outlierduel.com",
    # arrowaway.com 是浏览器弯曲箭头解谜游戏（点击箭头移出棋盘、
    # 三颗心、每日谜题与排行榜），纯游戏，按游戏口径一律拦
    "arrowaway.com",
    # flagdrill.com 是国旗问答练习站（看旗猜国家、四选一计时、
    # 每日一旗），纯问答游戏，按游戏口径一律拦
    "flagdrill.com",
    # footyquanta.com 是足球数据 API 平台（curl + API Key 调用、
    # 端点文档与套餐定价），纯 API 平台、浏览器里没有能直接用的
    # 工具，按 API 平台口径拦，与此前已封的 TokLab 同类
    "footyquanta.com",
    # translatorprices.com 是翻译耳机/手持机硬件比价表站（按首年
    # 成本排行、链官方商店购买），是导购价格目录不是能直接用的
    # 工具，按目录口径拦，与此前已封的 aipccompare.com 同类
    "translatorprices.com",
    # cyberwisdom.com.hk：UpLearn 7.0 企业学习管理系统（LMS）产品/
    # 营销页（了解产品、请求演示、联系团队三种入口，无直接可用的
    # 学习或管理工具界面），按“不收营销落地页/预约演示”口径拦
    # （2026-11-30 15:07 CST 轮：当日时间线混入，浏览器实测确认）
    "cyberwisdom.com.hk",
    # attachduo.com 是依恋风格测试问答站（12 道题、焦虑/回避打分、
    # $9.9 深度报告），站方自写“仅供自我反思与娱乐”，是问答测试不
    # 是能直接用的工具，按问答游戏口径拦，与此前已封的 Flag Drill
    # 同类（2026-11-30 15:07 CST 轮：当日时间线混入，浏览器实测确认）
    "attachduo.com",
    # zecview.com 是 Zcash 价格/屏蔽供应量/ETF 数据看板 + 研究文章站
    # （价格表、历史数据表、指南与新闻摘要），是数据内容站不是能直
    # 接用的工具，按数据目录口径拦，与此前已封的 tcg95.com 同类
    # （2026-11-30 15:07 CST 轮：当日时间线混入，浏览器实测确认）
    "zecview.com",
    # aicodewith.ai 是 Claude Code / Codex API 中转聚合平台（买额度、
    # 拿 API Key、接自己的编程工具调用），纯 API 平台、浏览器里没有
    # 能直接用的工具，按 API 平台口径拦，与此前已封的 TokLab 同类
    # （2026-11-30 15:07 CST 轮：当日时间线混入，浏览器实测确认）
    "aicodewith.ai",
    # echo.gmportal.net 是 Google Voice 替代界面 Echo 的产品营销页
    # （Chrome 扩展 + Windows 伴侣应用，Kickstarter 众筹中），核心
    # 功能须安装扩展/桌面应用才能用，网站本身只是营销页，按下载与
    # 营销落地页口径拦；只拦 echo 这一个子域，不封 gmportal.net
    # （2026-11-30 15:07 CST 轮：当日时间线混入，浏览器实测确认）
    "echo.gmportal.net",
    # artisanclo.com 是付费广告流量过滤/伪装（cloaking）服务营销页：
    # 核心功能须在自己的服务器上接一行代码或一个文件才能用，站内无
    # 点开即用的免费工具，按服务营销落地页口径拦（2026-11-30 19:37
    # CST 轮：当日热点榜第 6 位混入，浏览器实测确认）
    "artisanclo.com",
    # 2026-11-30 21:37 CST 轮热点榜/当日时间线自查补封（curl 实测确认）：
    # nylon.grandtheorem.com 是树莓派机器人 SDK（Baremetal on Pi、
    # Linux-Free），官网主推 Download，要下载安装到树莓派上才能用，
    # 不是浏览器里能直接用的工具；标题门同步加 sdk 规则
    "nylon.grandtheorem.com",
    # gh-stats.com 是自托管 GitHub 资料卡（站方自述 self-hostable SVG
    # card），站本身只是说明页，功能要自己托管才能用；标题门同步加
    # self-hostable 规则
    "gh-stats.com",
    # symphony.stavros.io 是自托管编码代理 Web UI（站方自述 self-hosted
    # web UI，runs on your own machine），要在自己的机器上跑，不是在
    # 网站上就能用的工具
    "symphony.stavros.io",
    # books.opendb.app（BooksFly）是图书发现/听书应用（15,000 本 HN
    # 推荐书、每本 100 条 AI 洞察），是图书内容浏览站，不是能直接用
    # 的工具
    "books.opendb.app",
    # citadel5.com：GS-Calc 是 Windows 桌面电子表格软件（站上写明
    # File size 8.25MB、System Windows 7-11 64-bit、winget install），
    # 须下载安装到本机才能用，不是浏览器里能直接用的工具；标题
    # “Edit 4GB+ CSV and multi-million-row XLSX files”不露安装痕迹，
    # 标题门拦不住，人工抽查封禁（2026-11-30 22:37 CST 轮：新到 HN
    # 条目混入当日时间线，浏览器实测确认）
    "citadel5.com",
    # superintelligence-plugins.com：MCP 服务器与智能体插件排行榜站
    # （246 tools scored、按分类罗列评分与用户数），是目录/排行榜不是
    # 能直接用的工具本身，与此前已封的 aitoolmix.com 同类；标题
    # “Rankings of MCP servers and agent plugins”不露目录痕迹，人工
    # 抽查封禁（2026-11-30 22:37 CST 轮：新到 HN 条目混入当日时间线，
    # 浏览器实测确认）
    "superintelligence-plugins.com",
    # opencommerce.sh：MCP 购物服务（让 Muse 跨店比价下单），站上只有
    # “Add to Muse”接入指引与营销文案，访客点开没有任何浏览器里能直接
    # 用的工具功能，与 Hookr、voicehook.ai 同类；域名后缀匹配，try/shop
    # 子域一并拦（2026-12-01 00:07 CST 轮：新到 HN 条目混入热点榜第 1
    # 条，浏览器实测确认）
    "opencommerce.sh",
    # non-ai-hacker-news.maxharrison.me：过滤掉 AI 帖子的 Hacker News
    # 信息流（带 AI 占比统计的 HN 标题列表），是新闻聚合/阅读内容，不
    # 是点开能用的工具，与 firstreport.cc 同类
    # （2026-12-01 00:07 CST 轮：新到 HN 条目混入热点榜，浏览器实测确认）
    "non-ai-hacker-news.maxharrison.me",
    # moatdaily.com：AI 财经新闻站（首页是每日简报、个股分析、财报解读等
    # 49 篇故事，核心是阅读内容），虽带交互式 3D 市场图，本质仍是新闻站，
    # 不是点开能用的工具，与 financialcrimes.fyi 同类
    # （2026-12-01 07:37 CST 轮：新到 HN 条目混入热点榜第 4 条，浏览器实测确认）
    "moatdaily.com",
    # 2026-12-01 08:07 CST 轮：DevHunt 11-24 周批次晚到 25 条，人工审
    # 描述后封禁 13 个非工具站（zh_title 为空才暴露，其余 12 条另补翻译）：
    # crow.rs 是原生桌面控制面板（自述 native desktop control plane，
    # 走 SSH 管 Linux 服务器），须下载安装到本机；interodin.com 是
    # Odin 模型的 LLM API（OpenAI/Anthropic 兼容接口供代码调用）；
    # openstarterkit.dev 是 Next.js SaaS 起手模板（代码模板，需下载）；
    # octen.ai 是实时搜索 API，本轮链接是其 API 订阅套餐定价页；
    # claudefa.st 是 Claude Code 的开发流程配置（本地 CLI 工具配置）；
    # kernstra.com 是嵌进自家网站的 PDF 查看/编辑组件（供开发者嵌入）；
    # messagingme.fr 是开发者 WhatsApp API + MCP 服务器 + Claude Code
    # 插件（域名后缀匹配，app 子域一并拦）；mirrorfly.com 是 AI 语音
    # 助手平台（CPaaS API/SDK，可自托管，本轮链接是 B2B 营销页）；
    # hockeysticky.com 是代运营的品牌曝光剧本服务（替你跑内容与 outreach）；
    # listingbott.com 是目录提交代办服务（替你向各目录提交、回报告）；
    # eeny.io 是 Slack 随机点名机器人（工具在 Slack 里，不在网站上）；
    # signalvault.io 是 AI 请求代理/SDK（改 base URL + 加 header 供代码
    # 调用）；lumicloud.ai 是给 AI 智能体跑的沙箱（E2B 兼容 API）；
    # 均按此前已封的同类口径（桌面应用 / 纯 API 平台 / 代码模板 /
    # 组件库 / 代办服务 / Slack 机器人）封整个域名
    "crow.rs", "interodin.com", "openstarterkit.dev", "octen.ai",
    "claudefa.st", "kernstra.com", "messagingme.fr", "mirrorfly.com",
    "hockeysticky.com", "listingbott.com", "eeny.io", "signalvault.io",
    "lumicloud.ai",
    # 2026-12-01 15:07 CST 轮：Ignlab/MakerHunt/HN 新到 50 条人工审描述后
    # 封禁 12 个非工具站（其余 38 条补翻译后上榜）：
    # whichsin.org 是七宗罪性格测验（答 14 道题出分、分享结果），纯娱乐
    # 问卷不是工具；dlenow.com 是每日 dle 类解谜游戏目录站（目录+游戏）；
    # toolcenter.ai 是 AI 工具目录站（3,700+ 工具罗列）；wordpuzzleworld.com
    # 是单词解谜游戏站，纯游戏按游戏口径拦；enginillion.net 是每日工程冷
    # 知识竞答（问答游戏）；onlineadventcalendar.org 是数字降临节日历
    # （每天开一扇门，季节性新奇页不是工具）；loommy.app 是桌面应用
    # （desktop island，计时/任务/听写须下载安装）；totpbox.com 是 Chrome
    # 扩展 2FA 验证器（浏览器扩展不收）；onehop.ai 是纯 LLM API 平台
    # （One API for frontier LLMs，拿 key 调接口）；agenticforbusiness.com
    # 是 AI 员工 Eva 的企业服务营销页（跟进/CRM/预约代办，无访客可直接用
    # 的工具）；banalo.business 是 AI 联合创始人代建服务（替 D2C 品牌配
    # 方、找供应商、开店）；why4.app 是人才测评 SaaS 营销页（首页只有
    # 产品介绍与 Login，无访客可直接用的工具，与 webless.ai 同类）
    "whichsin.org", "dlenow.com", "toolcenter.ai", "wordpuzzleworld.com",
    "enginillion.net", "onlineadventcalendar.org", "loommy.app",
    "totpbox.com", "onehop.ai", "agenticforbusiness.com",
    "banalo.business", "why4.app",
    # 2026-12-01 23:37 CST 轮自查补封（浏览器实测确认）：
    # familyviewed.wiki 是每日维基百科浏览量竞猜游戏（每天一题、猜哪
    # 个词条浏览量最高），整站只有游戏玩法，纯游戏按游戏口径一律拦；
    # bignews.day 是新闻站（“a news site that catalogs talking points
    # like folktales”，The Wire/Features/BND 指数均为新闻内容），不
    # 是能直接用的工具；两站均按整站口径封域名
    "familyviewed.wiki", "bignews.day",
    # glittermap.io：滑稽戏/歌舞表演活动目录站（自称 "The directory of
    # tease"，190 个演出按地图与时间罗列），是活动目录页不是能直接用的
    # 工具，目录页按收录标准一律拦（2026-12-02 04:07 CST 轮：新到 HN
    # 条目混入当日时间线与热点榜，浏览器实测确认）
    "glittermap.io",
    # 2026-12-02 04:37 CST 轮：热点榜混入 4 个非工具站，浏览器实测确认——
    # traction.day 是每日产品人气排行榜（按注册/购买数排名的产品目录），
    # mathfell.com 是 AI 数学难题说法核查账本（参考性内容页），
    # 2shell.wtf 是 AI 时代远程执行漏洞名录（参考目录），
    # dialofdoom.com 是 AI 末日预测盘（每日更新的数据展示/娱乐页）；
    # 四站都不是点开能直接用的工具，按收录标准一律拦
    "traction.day", "mathfell.com", "2shell.wtf", "dialofdoom.com",
    # 2026-12-02 06:07 CST 轮：浏览器实测确认——
    # leviyra.com 是互动叙事站，首页即登录墙（Continue with Google/
    # 邮箱密码登录），未登录看不到任何工具功能；
    # gitdb.net 是为 AI 智能体做的 Git 服务营销页（定价/架构/基准），
    # 真正服务须注册后接 API/MCP 或装 VS Code 扩展，浏览器里无法直接用；
    # 两站都不是点开能直接用的工具，按收录标准一律拦
    "leviyra.com", "gitdb.net",
    # sidedoorreview.com：职业背书档案平台（收集同事/客户的五星评价与
    # 视频推荐，建成可分享的职业档案），是个人档案托管服务不是工具，
    # 没有访客输入并得到结果的工具功能；与 webless.ai 同类
    # （2026-12-02 11:07 CST 轮：新到 MakerHunt 条目混入热点榜第 12 条，
    # 浏览器实测确认）
    "sidedoorreview.com",
    # 2026-12-02 16:07 CST 轮：浏览器实测确认——
    # aboutamazon.com 是亚马逊官方新闻站（/amazon-ergo 是
    # “Introducing Amazon Ergo”5 分钟新闻稿，模型本身是开源权重、
    # 须下载自托管或经 Bedrock 调用；同站还有 AWS Quick Docs 新闻稿），
    # 全站页面都是文章不是工具；ateliersocial.io/ai-agents 是
    # Atelier Social 的 MCP 服务器页（“MCP server for AI agents”、
    # 安装须在终端跑 claude mcp add），成品是供 AI 客户端调用的
    # MCP 端点，同已封的 Hookr、TokLab 等纯 API/MCP 平台，浏览器里
    # 无法直接用；两条本轮都已混入热点榜，域名封禁
    "aboutamazon.com", "ateliersocial.io",
    # 2026-12-02 21:37 CST 轮：9 条未翻译新到条目逐站实测（curl 拉首页正文），
    # 5 个泄漏——withvibe.dev 是自托管 AI 开发环境（简介与首页均明写
    # Self-hosted / Runs on your infrastructure），按自托管口径拦；
    # landbase.com 是给 AI 智能体用的企业数据平台（MCP/CLI/API 供智能体
    # 调用），纯 API 平台，浏览器里没有能直接用的工具；
    # buildrship.xyz 是新品发布目录站（按周罗列待发布产品），目录页一律拦；
    # thrivea.com 是 HRIS SaaS 营销页（只有产品介绍/定价/登录注册，没有
    # 访客点开能直接用的工具，与 webless.ai、evon.tr 同类）；
    # 四站均按整站口径封域名
    "withvibe.dev", "landbase.com", "buildrship.xyz", "thrivea.com",
    # 2026-12-02 21:37 CST 轮：Caelix（caelix.tech）是 OpenGraph 社交卡片
    # 渲染 API（“Deterministic OpenGraph & Social Card Rendering API”、
    # “Instant Free API Key”），产品本身是供代码调用的 API，Playground
    # 只是 API 演示，不是访客能直接用的工具；按纯 API 平台口径封整个域名
    "caelix.tech",
    # 2026-12-03 00:37 CST 轮：Warpgate（warpgate.null.page）是开源
    # SSH/RDP/K8s 堡垒机/PAM，官网明写“a single binary (or a Docker image)
    # that you download and run locally on your own infrastructure”，须下载
    # 部署到自己服务器上才能用，是自托管工具，按“自托管工具不收”口径封
    # 整个域名；Fishoid（fishoid.net）是虚拟鱼缸模拟 + 圣诞树装饰 +
    # Advent 小游戏，整站是观赏模拟与游戏娱乐，没有工具产出，纯游戏按
    # 游戏口径一律拦；两条本轮都已混入当日时间线，页面/HN 摘要实测确认
    "warpgate.null.page", "fishoid.net",
    # box2unlock.github.io：Look 极简 CSS 框架的官网（整页是框架样式
    # 演示与文档，框架须下载集成进自己项目才能用），不是点开能直接用
    # 的工具网站，按“代码框架/库不收”口径封整个域名；标题门同步加
    # framework 规则（2026-12-03 07:37 CST 轮：Look 已进热点榜第 3 条，
    # 浏览器实测确认）
    "box2unlock.github.io",
    # 2026-12-03 21:07 CST 轮实测封禁：SoftBrixAI（softbrixai.com）
    # 是 AI 软件开发公司营销页（“Custom AI Software Development
    # Company”、接单做企业级 AI 应用），站上没有能直接用的工具，
    # 按收录标准封整个域名；本轮已混入热点榜与当日时间线
    "softbrixai.com", "www.softbrixai.com",
    # 2026-12-04 00:07 CST 轮：浏览器实测确认——
    # depthfield.photo 是 Mac 桌面修图应用 DepthField Photo 的官网
    # （"run on your Mac"、Core ML/Apple Neural Engine、14 天试用后
    # 一次性买断），须下载安装到 Mac 上才能用，不是浏览器里能直接
    # 用的工具；标题门同步加“平台 + editor”规则
    # api.sisoco.co.uk 是 Sisoco One 的官网：英国/欧盟公司核查的
    # MCP 服务器与 API 平台（接 ChatGPT/Claude 或拿 API key 调接口，
    # £499/年起），站上没有访客点开能直接用的工具，按纯 API/MCP
    # 平台口径封整个域名；两条本轮都已混入热点榜
    "depthfield.photo", "api.sisoco.co.uk",
    # 2026-12-04 06:37 CST 轮：浏览器实测确认——
    # kapoof.app 是 macOS 桌面应用 Kapoof 的官网（"Kapoof for Mac"、
    # 须 macOS 26+、一次性买断、要 Accessibility 与 Screen Recording
    # 权限），给 Mac 窗口加关闭动画的本地应用，须下载安装才能用，
    # 不是浏览器里能直接用的工具；首页被 Cloudflare 挑战页挡住，
    # 实测看不到安装信号才漏网；本轮已混入热点榜
    "kapoof.app",
    # 2026-12-04 14:37 CST 轮：实测确认——
    # thinpack.dev 是 Thinpack.js 打包 CLI 的官网（Rust 打包器，
    # thinpack-cli 须下载安装到本机才能用），链到的 /how-it-works
    # 是“怎么把 tsc 打进 9 MiB”的原理解释页，不是浏览器里能直接用
    # 的工具；标题不露安装痕迹、实测放行，本轮已混入热点榜第 2 条
    "thinpack.dev",
    # 2026-12-04 17:37 CST 轮：浏览器实测确认——
    # propello.app 是 AI 建站/托管平台营销页（接 Claude/Codex/Cursor
    # 后由 AI 在云端建站、$8/月起托管上线），站上没有访客点开能直接
    # 用的工具，与 webless.ai 同类；本轮已混入热点榜第 1 条
    # inferencejungle.com 是实体边缘 AI 硬件租赁服务页（$4.50/月会员
    # + $0.10/小时租树莓派 5/Intel N150 板子、SSH 连上去跑模型），
    # 租的是物理硬件不是浏览器工具，站上只有选板/付费/租赁入口；
    # 本轮已混入热点榜第 11 条
    # cargame.club 是浏览器在线赛车游戏大厅（输昵称点 Drive 开始、
    # Leaderboard/车库/房间对战），纯游戏按游戏口径一律拦；
    # 本轮已混入当日时间线
    "propello.app", "inferencejungle.com", "cargame.club",
    # 2026-12-04 20:07 CST 轮：浏览器实测确认——
    # hypeorslop.com 是每小时更新的 AI 新闻站（首页即 Live AI news
    # 信息流，核心是阅读新闻内容），不是点开能直接用的工具，
    # 按“新闻不收”口径封整个域名，与 moatdaily.com、bignews.day
    # 同类；本轮已混入热点榜第 7 条
    "hypeorslop.com",
    # directory.tweet-brain.com：X 文章目录站（Article Directory，按
    # 主题浏览 X 文章，Trending/Top/New 榜单），整站是文章目录与阅读
    # 内容，没有访客输入并得到结果的工具功能，按“目录页不收”口径封
    # 整个域名（2026-12-04 22:07 CST 轮：新到 HN 条目混入热点榜，
    # 浏览器实测确认）
    "directory.tweet-brain.com",
    # makeroo.app：新产品发布目录站（自述 "launch your product where
    # people and agents find it"，首页即 Shipping now / Newest launches
    # 产品榜单、按分类浏览产品），整站是产品目录与发布入口，没有访客
    # 点开能直接用的工具功能，按“目录页不收”口径封整个域名，与已封的
    # supaaah.com、aitoolfinder.org 同类（2026-12-04 23:37 CST 轮：
    # 新到 MakerHunt 条目混入热点榜第 5 条，浏览器实测确认）
    "makeroo.app",
    # 抽查确认不是在线工具（2026-12-05 03:07 CST 轮，浏览器实测）：iFloat
    # 是原生 macOS 画中画应用（官网自述“原生 macOS 应用”、需 macOS 15.2+、
    # 按设备买断 9.99 美元、14 天全功能试用下载），须下载安装才能用，不是
    # 能在浏览器里直接用的工具；页面内容是中文，英文下载/平台信号验不出来，
    # 标题也不露痕迹，标题门与实测都拦不住，域名封禁
    "ifloat.app",
    # 抽查确认不是在线工具（2026-12-05 05:07 CST 轮，curl 实测）：
    # werob.de 是德国机器人系统集成商的公司官网（“Der Systemintegrator
    # für Robotik”，卖机器人部署服务：八周上线、200 台机器人在用），
    # 整站是企业营销与服务介绍，没有访客点开能直接用的工具功能，
    # 按“公司/服务站不收”口径封整个域名；本轮已混入热点榜，
    # 标题只有一个词“werob”、无简介，标题门与实测都拦不住
    "werob.de",
    # 抽查确认不是在线工具（2026-12-05 05:07 CST 轮，curl 实测）：
    # ICDepo 是深圳电子元器件分销商的网店（“Your Chip Warehouse”，
    # 首页即型号搜索 + 发 BOM 拿美元报价，收 VISA/PayPal/西联），
    # 核心是卖芯片现货、按单询价，型号搜索只是网店的商品目录搜索，
    # 不是点开能直接用的工具；按“网店/卖货站不收”口径封整个域名，
    # 与已封的售卖服务 Dotleadlist 同类；本轮已混入热点榜
    "icdepo.com",
    # 抽查确认不是在线工具（2026-12-05 05:37 CST 轮，curl 实测）：
    # atlaspve.com 是 Proxmox 自托管运维层（官网自述 "Installs with
    # one command"、"Runs on the Proxmox host"、"Not SaaS"，产品装在
    # Proxmox 主机上），须下载安装才能用，不是浏览器里能直接用的
    # 工具，按“自托管/须下载安装不收”口径封整个域名；本轮已混入
    # 热点榜，标题“Offline Proxmox patch topology”不露安装痕迹
    "atlaspve.com",
    "www.atlaspve.com",
    # 抽查确认不是在线工具（2026-12-05 05:37 CST 轮，curl 实测）：
    # losslesslocker.com 是个人音乐云盘/流媒体服务（"Upload the music
    # you own. Stream it … 25 GB free, 1 TB for $4.99 a month"，另有
    # iPhone/Apple Watch/CarPlay 应用），核心是存歌听歌的流媒体服务，
    # 不是转换/生成/计算/编辑类工具，与已封的 Matikiri（音乐流媒体站）
    # 同类；本轮已混入热点榜，封整个域名
    "losslesslocker.com",
    "www.losslesslocker.com",
    # 2026-12-05 16:07 CST 轮自查补封（Ignlab 大批量上新，48 条新到里
    # 实测/审描述确认 17 个泄漏，标题均不露痕迹；封整个域名）：
    # Seven Virtues Test（sevenvirtuestest.com）与 Vicerra（vicerra.app）
    # 都是人格/美德测试（"7 deadly sins test — 28 questions"），按人格
    # 测试语义泄漏口径拦；Geometry Dash Spam 是纯游戏站（wave practice、
    # CPS tests、clicking rhythm）；ROB RUN Map 是游戏 ROB RUN 的粉丝地图；
    # Jupiter Incident（jupiterincident.app）是 TikTok 梗 lore 档案站
    # （12 篇指南 +  transcripts + 粉丝卡片工坊），内容站不是工具；
    # Unbound（project-freedom-beta-2026.knowinginn5.chatgpt.site）是
    # 照片视频社交 beta 平台，不是工具；Prosperity Consultants 是信贷
    # 教育/咨询内容站；MAPTRUST（maptrust.net）是买卖 Fortnite 地图的
    # 市场；HealGardens 是可漫游的像素小镇游戏化学习体验，不是工具；
    # Tack+（tackplus.app）与 Mac+（macplus.pro）与 WUMC（wumc.app）
    # 都是 macOS 桌面应用（须下载安装）；IP-API.io 是纯 API 平台（须调
    # API 才能用，按 11-18 与 12-04 纯 API 口径拦）；Flicknexs 是 OTT
    # 视频平台、Wcart 是 headless 电商平台、Warmloop 是 AI SDR 外联服务、
    # Lockie 是 14 个 Claude skills 下载包，均不是点开能用的工具
    "sevenvirtuestest.com",
    "www.sevenvirtuestest.com",
    "vicerra.app",
    "www.vicerra.app",
    "geometrydash-spam.com",
    "www.geometrydash-spam.com",
    "robrunmap.com",
    "www.robrunmap.com",
    "project-freedom-beta-2026.knowinginn5.chatgpt.site",
    "prosperityconsultants.net",
    "www.prosperityconsultants.net",
    "maptrust.net",
    "www.maptrust.net",
    "jupiterincident.app",
    "www.jupiterincident.app",
    "tackplus.app",
    "www.tackplus.app",
    "macplus.pro",
    "www.macplus.pro",
    "wumc.app",
    "www.wumc.app",
    "healgardens.com",
    "www.healgardens.com",
    "ip-api.io",
    "www.ip-api.io",
    "flicknexs.com",
    "www.flicknexs.com",
    "wcart.io",
    "www.wcart.io",
    "warmloop.org",
    "www.warmloop.org",
    "lockieapp.com",
    "www.lockieapp.com",
    # reddark.my.id：Blogger 博客站（印尼语跑步球衣设计指南文章站，首页
    # 即长文 "Desain Jersey Lari: Panduan Lengkap…"），整站是阅读型文章
    # 内容，不是点开就能用的工具（2026-12-05 17:37 CST 轮：热点榜第 12
    # 条混入，browser.open 实测确认；域名后缀匹配，www 子域一并拦）
    "reddark.my.id",
    "www.reddark.my.id",
    # os-nova.ai：OSNOVA 企业 AI 平台营销页（"Your company's own AI
    # platform"，接 ERP/邮箱/共享盘），站内只有 Book a demo、定价与合作，
    # 没有访客点开能直接用的工具，与 webless.ai、evon.tr 同类（只能预约
    # 演示的企业服务站）（2026-12-05 22:37 CST 轮：热点榜混入，实测确认）
    "os-nova.ai",
    # hsj-us.com：HSJ USA 美国公司注册代办服务站（LLC/公司注册、EIN 与
    # 后续商务服务），是售卖代办服务的服务站，不是点开能用的工具
    # （2026-12-05 22:37 CST 轮：热点榜混入，实测确认）
    "hsj-us.com",
    "www.hsj-us.com",
    # toat.bot：Toat 个人智能体等候页（"Your agent, with a smartphone"），
    # 页上明写 Coming soon，只有登录/等候入口，没有能直接用的工具
    # （2026-12-05 22:37 CST 轮：12-02 日报归档复查发现混入，实测确认）
    "toat.bot",
    # playtoearn.com：区块链游戏目录站（"the best source to find
    # Play-To-Earn Crypto & NFT Blockchain Games"，3000+ 游戏数据库、
    # 排名与新闻），整站是游戏发现目录，不是点开就能用的工具；按
    # “不收目录页”与游戏口径（纯游戏相关一律拦）拦（2026-12-06
    # 04:37 CST 轮：热点榜混入，摘要自述与搜索核实确认；域名后缀
    # 匹配，www 子域一并拦）
    "playtoearn.com",
    "www.playtoearn.com",
    # freetoolzones.com：免费工具目录站（"Get 500+ useful online tools"，
    # 按分类罗列工具），是目录不是能直接用的工具本身，与 aitoolmix.com、
    # aitoolfinder.org 同类（2026-12-06 15:07 CST 轮：热点榜混入，实测确认）
    "freetoolzones.com",
    "www.freetoolzones.com",
    # animecrusadersx.net：Roblox 游戏 Anime Crusaders X 的攻略站（兑换码、
    # 强度榜、队伍搭配、Wiki），纯游戏内容，按游戏口径一律拦
    # （2026-12-06 15:07 CST 轮：热点榜混入，实测确认）
    "animecrusadersx.net",
    "www.animecrusadersx.net",
    # petitplanetwiki.net：Petit Planet 游戏的非官方 Wiki/攻略站（指南、
    # 数据、新闻），纯游戏内容，按游戏口径一律拦
    # （2026-12-06 15:07 CST 轮：热点榜混入，实测确认）
    "petitplanetwiki.net",
    "www.petitplanetwiki.net",
    # shortgamestoplay.com：纯小游戏站（LightPlay Lab：颜色拼图、迷宫等
    # 短游戏合集），纯游戏，按游戏口径一律拦
    # （2026-12-06 15:07 CST 轮：热点榜混入，实测确认）
    "shortgamestoplay.com",
    "www.shortgamestoplay.com",
    # guesswhomaker.net：Guess Who 猜人物游戏的可玩页，是纯游戏不是工具，
    # 按游戏口径一律拦（2026-12-06 15:07 CST 轮：热点榜混入，实测确认）
    "guesswhomaker.net",
    "www.guesswhomaker.net",
    # dailyorbs.co：每日 trivia 解谜小游戏站（每天 4 道解谜题），纯游戏，
    # 按游戏口径一律拦（2026-12-06 15:07 CST 轮：热点榜混入，实测确认）
    "dailyorbs.co",
    "www.dailyorbs.co",
    # quizhint.com：在线解谜/问答小游戏站（单词、逻辑、数字、 trivia 游戏
    # 合集），纯游戏，按游戏口径一律拦
    # （2026-12-06 15:07 CST 轮：热点榜混入，实测确认）
    "quizhint.com",
    "www.quizhint.com",
    # squillion.wiki：Squillion 游戏的 Wiki/练习场（指南、题库、策略），
    # 纯游戏内容，按游戏口径一律拦
    # （2026-12-06 15:07 CST 轮：当日时间线混入，实测确认）
    "squillion.wiki",
    "www.squillion.wiki",
    # trollheimgnomes.org：Trollheim Gnomes 游戏的非官方 Wiki/攻略站，
    # 纯游戏内容，按游戏口径一律拦
    # （2026-12-06 15:07 CST 轮：当日时间线混入，实测确认）
    "trollheimgnomes.org",
    "www.trollheimgnomes.org",
    # superins.net：Instagram 下载器浏览器扩展（"Instagram Downloader
    # for Chrome and Edge"），须装扩展才能用，不是浏览器里能直接用的工具
    # （2026-12-06 15:07 CST 轮：当日时间线混入，实测确认）
    "superins.net",
    "www.superins.net",
    # macyun.top：云 Mac 租赁服务站（Mac mini / Mac Studio 按月出租），
    # 是售卖租赁服务的服务站，不是点开能用的工具
    # （2026-12-06 15:07 CST 轮：当日时间线混入，实测确认）
    "macyun.top",
    "www.macyun.top",
    # fortune.power-worker.com：AI 算命/八字娱乐页（输入生辰出 2027 年
    # 运程视频），是娱乐内容不是工具，与人格测试、AI 伴侣聊天同类语义泄漏
    # （2026-12-06 15:07 CST 轮：当日时间线混入，实测确认）
    "fortune.power-worker.com",
    # pathformai.cn：研究图表模板售卖站（模板商店、定制绘图服务、定价页），
    # 是售卖页不是点开能用的工具
    # （2026-12-06 15:07 CST 轮：当日时间线混入，实测确认）
    "pathformai.cn",
    "www.pathformai.cn",
    # shipfree.dev：免费开发者权益目录站（154 项免费额度清单、每周核验），
    # 是目录/清单页不是能直接用的工具本身
    # （2026-12-06 15:07 CST 轮：当日时间线混入，实测确认）
    "shipfree.dev",
    "www.shipfree.dev",
    # brawlpoll.com：对战投票娱乐站（"Who Would Win in a Fight? Vote &
    # See Who Wins"），是投票游戏不是工具，按游戏口径一律拦
    # （2026-12-06 15:07 CST 轮：热点榜混入，实测确认）
    "brawlpoll.com",
    "www.brawlpoll.com",
    # learningtail.com：儿童文化学习产品售卖站（商店、会员、课程产品），
    # 是售卖页不是点开能用的工具
    # （2026-12-06 15:07 CST 轮：当日时间线混入，实测确认）
    "learningtail.com",
    "www.learningtail.com",
    # headless-uvsqzlyexcs-fretbeater033-140d.wix-site-host.com：TSOS
    # Thompson Services 企业经营系统介绍页（Wix 托管的公司故事/服务页），
    # 不是点开能用的工具（2026-12-06 15:07 CST 轮：当日时间线混入，实测确认）
    "headless-uvsqzlyexcs-fretbeater033-140d.wix-site-host.com",
    # datatoolsstudio.mooo.com：Data Tools Studio 数据工具目录页（站上只有
    # 工具介绍，点开全跳到 Apify 上的 Actor，工具不在本站运行），是目录页
    # 不是能直接用的工具本身（2026-12-06 15:07 CST 轮：当日时间线混入，实测确认）
    "datatoolsstudio.mooo.com",
    # shortdramawords.com：短剧发现/推荐站（"Find your next short drama"，
    # 首页是当日推荐短剧榜与标题词浏览），访客只能浏览剧目、不能在站上
    # 完成任何工具任务，是内容发现站不是能直接用的工具
    # （2026-12-06 20:07 CST 轮：已混入热点榜，browser.open 实测确认）
    "shortdramawords.com",
    "www.shortdramawords.com",
    # monstro-x.com：武术学校管理 SaaS 营销站（/industries/martial-arts
    # 是"Best Martial Arts School Management Software"营销页：功能介绍、
    # 定价 $99/$299 月费、移动应用下载），点开是售卖/营销页、站上没有
    # 能直接在浏览器里用的工具；整站都是该 SaaS 的营销页，封整个域名
    # （2026-12-06 20:07 CST 轮：已混入热点榜，browser.open 实测确认）
    "monstro-x.com",
    "www.monstro-x.com",
    # quadrillioncarrots.site：游戏《Quadrillion Carrots》（第一人称收胡
    # 萝卜游戏）的攻略指南站（仓库保险箱密码、田地钥匙、机器人自动化等
    # 玩法指南），整站都是游戏内容，是阅读型指南站不是点开能用的工具；
    # 纯游戏按游戏口径一律拦，与 probablystolenguide.com 同类
    # （2026-12-06 22:07 CST 轮：新到 MakerHunt 条目混入热点榜第 1 条，
    # browser.open 实测确认）
    "quadrillioncarrots.site",
    "www.quadrillioncarrots.site",
    # games123.net：Summit Smash 回合制炮兵游戏站（瞄准开火、买火药、
    # 收税治国，纯游戏），按游戏口径一律拦，封整个域名
    # （2026-12-07 07:37 CST 轮：已混入热点榜，browser.open 实测确认；
    # 标题门同步加 artillery game）
    "games123.net",
    "www.games123.net",
    # launchzone.co：LaunchZone Submissions 是人工代提交服务站（"we submit
    # your product to directories by hand"、"A real person submits"），
    # 访客在站上用不了任何工具、买的是人工代办服务；submit.launchzone.co
    # 跳转到 launchzone.co/done-for-you；LaunchZone 本身也是目录站。
    # （2026-12-07 09:07 CST 轮：ListBulb 批量新到条目混入热点榜，简介实测确认）
    "launchzone.co",
    "www.launchzone.co",
    # glasslineapp.com：Glassline 是 Windows 11 桌面应用（Mac 风格菜单栏
    # 与 Dock），"Free for 7 days, then $9.99 once on the Microsoft Store"，
    # 须下载安装、走应用商店购买，不是浏览器里能直接用的工具。
    # （2026-12-07 09:07 CST 轮：ListBulb 批量新到条目混入热点榜，简介实测确认）
    "glasslineapp.com",
    "www.glasslineapp.com",
    # tripcircle.us：TripCircle 是组团旅行手机应用（"the group travel app"），
    # 本轮只有等候名单（"Join the waitlist"），点开用不了工具本身。
    # （2026-12-07 09:07 CST 轮：ListBulb 批量新到条目混入热点榜，简介实测确认）
    "tripcircle.us",
    "www.tripcircle.us",
    # upbiddr.com：项目/创作者/品牌发现与排名平台（"Discover Projects,
    # Creators & Brands"、Ranking Cards 排行榜），访客只能浏览别人的
    # 项目卡片，是目录站不是能直接用的工具本身
    # （2026-12-07 11:07 CST 轮：已混入热点榜第 8 位，browser.open 实测确认）
    "upbiddr.com",
    "www.upbiddr.com",
    # uscondor.org：Condor 记账单位参考发布站（每日数值表、历史数据表、
    # FAQ 与说明文章），HN 摘要亦称 Article URL；站上没有可交互的换算/
    # 计算工具，是阅读型参考页不是能直接用的工具
    # （2026-12-07 11:07 CST 轮：已混入热点榜，browser.open 实测确认）
    "uscondor.org",
    "www.uscondor.org",
    # whatupsf.com：旧金山演出艺人网络电台（首页只有 "Tuning in…"），
    # 访客只能收听音乐流，是娱乐内容站不是能直接用的工具
    # （2026-12-07 11:07 CST 轮：已混入当日时间线，browser.open 实测确认）
    "whatupsf.com",
    "www.whatupsf.com",
    # magsgalore.popblender.com：互联网档案馆杂志阅览室/索引（"a reading
    # room of magazines from the Internet Archive"），是杂志目录站不是
    # 能直接用的工具本身（2026-12-07 11:07 CST 轮：已混入当日时间线，
    # browser.open 实测确认）
    "magsgalore.popblender.com",
    # anonymath.ai：AI 生成数学论文的公开档案馆（"An open archive for
    # AI-generated math"），访客只能浏览投稿，是内容档案站不是能直接
    # 用的工具（2026-12-07 11:07 CST 轮：已混入当日时间线，browser.open 实测确认）
    "anonymath.ai",
    "www.anonymath.ai",
    # venturenews.fyi：创投融资新闻聚合站（"Hacker News for funding
    # rounds"，首页全是融资新闻标题与投票链接），是新闻站不是能直接
    # 用的工具（2026-12-07 16:07 CST 轮：已混入当日时间线，browser.open 实测确认）
    "venturenews.fyi",
    # morrowos.com：AI 智能体平台营销页（须预约 15 分钟演示接入，站内
    # 只有演示申请与产品介绍，没有访客点开能直接用的工具；另提供本地
    # 与自托管部署），与 webless.ai、evon.tr 同类（2026-12-07 16:07 CST 轮：
    # 已混入精选，browser.open 实测确认）
    "morrowos.com",
    # muzychenko.net：Virtual Audio Cable（Windows 音频驱动）的官网，
    # 整站围绕须下载安装的 Windows 驱动产品（支持 Win XP–11），不是
    # 浏览器里能直接用的工具（2026-12-07 16:07 CST 轮：已混入当日归档，
    # browser.open 实测确认）
    "muzychenko.net",
    # contextwaise.com：生产 AI 上下文优化 API 平台（"Add it with one
    # API call"，按 token 计费的开发者 API 服务），站内没有访客点开能
    # 直接用的工具，是纯 API 平台不是工具网站，与 webless.ai 同类
    # （2026-12-07 17:07 CST 轮：已混入热点榜，实测确认）
    "contextwaise.com",
    # neurips-town.vercel.app：NeurIPS 2026 虚拟小镇（"walk the poster
    # halls"），访客只能在虚拟会场里逛海报展厅，是可观看/漫游的互动
    # 体验不是工具，没有输入并得到结果的工具功能，与 agentlayover.io
    # 同类（2026-12-07 17:07 CST 轮：已混入当日时间线，实测确认）
    "neurips-town.vercel.app",
    # 2026-12-08 15:37 CST 轮自查补封（browser.open 实测确认，本轮 54 条
    # 新到里抽查出 9 个泄漏，其中 2 条已进热点榜）：
    # hungergameguide.com：HUNGER 游戏的非官方攻略站（武器/地图/补丁
    # 说明与新手提示），整站是游戏内容页，没有访客能输入并得到结果
    # 的工具功能，按“不收文章/游戏相关内容”拦；热点榜第 6 条混入
    "hungergameguide.com",
    # boxofplay.com：每日游戏答案与提示站（Krillion/Mineillion 等猜谜
    # 答案、剧透提示）加浏览器游戏厅，核心是玩游戏/帮人过关，纯游戏
    # 按游戏口径一律拦，与此前已封的 krillionhint.com 同类；热点榜
    # 第 4 条混入
    "boxofplay.com",
    # 2027bingo.app：2027 宾果卡制作器（好友填预测、连线算 bingo），
    # 产品本身就是一场宾果游戏，制卡只是玩法的一部分，没有完成任务
    # 的工具功能，纯游戏按游戏口径一律拦；标题门同步加 bingo 规则
    "2027bingo.app",
    # bananafinger.com：RYVO 在线棋盘游戏站（多米诺、国际象棋、ludo、
    # 桌游），站内卖钻石充值包并挂“下载应用”，纯游戏 + 须下载应用，
    # 按游戏口径一律拦
    "bananafinger.com",
    # easyx.dev：EasyX 是 Chrome 扩展（为 x.com 写推/翻译的插件），
    # 官网自述“Chrome 扩展”，核心功能须安装扩展才能用，浏览器扩展
    # 一律拦
    "easyx.dev",
    # freetrial.here：FreeTrial 是 12 个工具免费试用条款的目录页（试用
    # 天数、要不要卡、多少钱），每条只链出到厂商站，站内没有能直接
    # 用的工具，按“不收目录页”拦；热点榜第 2 条混入
    "freetrial.here",
    # governance.bhanuj.ai：AIGP 是开源 AI 治理平台，官网是营销/研究
    # 内容页（案例演示、功能介绍），没有能在浏览器里直接用的工具，
    # 平台本身须安装集成，按“不收营销页/须安装”拦；热点榜第 10 条混入
    "governance.bhanuj.ai",
    # wickiqsystem.com：WickIQ 是 AI 业务增长代运营平台（LinkedIn 获客、
    # 代发外联、包 10 个预约的托管服务），访客点开没有能免费直接用的
    # 工具，按“售卖页/预约演示不收”口径拦，与 foldeo.cc 同类；信源
    # 给的标题是无意义的“6”
    "wickiqsystem.com",
    # theartificialorganisation.com：TAO 是 200 澳元/人/月的全能业务
    # 平台（CRM + AI 助手 Andy），免费试用须留资料等电话来开通，访客
    # 点开没有能直接用的工具，按“售卖页/预约演示不收”口径拦，与
    # foldeo.cc 同类
    "theartificialorganisation.com",
    # 2026-12-10 07:37 CST 轮自查补封：热点榜混入，browser.open 实测确认——
    # HappyWan API（happywanapi.net）：托管的 HappyWan 视频生成 REST API，
    # 用法是注册领 hw_live_ 密钥、调接口按秒计费，页上只有 API 文档、定价
    # 与成本计算器，Playground 只是示例调用；纯 API 平台按 11-18 清理
    # 先例一律拦；离线验过全库 8772 条，仅命中本条，0 误伤
    "happywanapi.net",
    # 2026-12-11 06:07 CST 轮自查补封：热点榜混入，browser.open 实测确认——
    # Muart API（muart.ai）：统一生成式媒体 REST API 平台（图片/视频/音频），
    # 用法是注册领 API 密钥、curl 调 /v1/generations 按量计费，另有 SKILL.md
    # 与远程 MCP 服务器供 AI 智能体调用；页上“Try a model in the browser”
    # 只是模型选择器，工具本身须凭密钥调接口才能用，访客点开没有能直接
    # 用的工具；纯 API 平台按 11-18 清理先例一律拦；离线验过全库 8976 条，
    # 仅命中本条，0 误伤
    "muart.ai",
    # Alder（meetalder.com）：B2B 应收账款 AI 员工营销页，只有产品介绍
    # 与“Book a demo”，须接 ERP、开户 onboarding 才能用，访客点开没有
    # 能直接用的工具，按“不是工具网站”拦；离线验过全库 8772 条，
    # 仅命中本条，0 误伤
    "meetalder.com",
    # Bambu Bar（bambubar.app）：浏览器实测确认——Mac/Windows 菜单栏桌面
    # 应用（“Drop it in Applications”“Run the installer”），监控 3D 打印机
    # 须下载安装，一次性 $9.99 授权，按“需要下载安装的工具不算”拦；
    # 离线验过全库 8772 条，仅命中本条，0 误伤
    "bambubar.app",
    # MentorPass（mentorpass.co）：浏览器实测确认——电商导师 1:1 咨询预约
    # 市集（按场次付费约专家通话），卖的是真人咨询服务，站内没有能直接
    # 用的工具，按“不收目录/服务市集”拦；离线验过全库 8772 条，
    # 仅命中本条，0 误伤
    "mentorpass.co",
    # EstateLark（estatelark.com）：浏览器实测确认——遗嘱认证房产线索数据
    # 库订阅服务（$99/月起），卖的是按县订阅的线索名单与跟进计划，站内
    # 没有点开就能用的工具，按“不收目录/数据售卖页”拦；离线验过全库
    # 8772 条，仅命中本条，0 误伤
    "estatelark.com",
    # StaticBox（staticbox.co）：浏览器实测确认——给 AI 智能体的云端常驻
    # Chrome 租赁服务（固定住宅 IP、$5/月），访客须通过 agent 接入，站内
    # 没有点开就能用的工具，按“不是工具网站”拦；离线验过全库 8772 条，
    # 仅命中本条，0 误伤
    "staticbox.co",
    # 2026-12-11 03:37 CST 轮自查补封：热点榜混入两条纯游戏，browser.open
    # 实测确认——
    # Modak Online（modakmmo.com）：浏览器 MMORPG（首页韩文“모닥 온라인”，
    # “게임을 불러오는 중입니다…”加载游戏、“게임 시작”开始游戏），纯游戏按
    # 游戏口径一律拦；标题门同步加 mmorpg 规则；离线验过全库 9007 条，
    # 仅命中本条，0 误伤
    "modakmmo.com",
    "www.modakmmo.com",
    # Lingey Ping（lingey-ping.vercel.app）：浏览器里荡巨型竹秋千的模拟
    # 玩具（“Hold Space to swing higher”），只能玩、没有完成任务的工具
    # 功能，纯游戏按游戏口径一律拦
    "lingey-ping.vercel.app",
    # 2026-12-14 02:07 CST 轮自查补封（browser.open 实测确认）：Suave Art
    #（suave-art.com/live）是观看自主 AI 画家实时作画的直播/画廊站
    #（"Watch an AI artist choose a subject, mix pigments and revise a
    # painting live"），访客只能观看与逛画廊、没有能输入并得到结果的
    # 工具功能，是娱乐内容站不是工具网站；已混入本轮热点榜第 4 名；
    # 离线验过全库 9583 条，仅命中本条，0 误伤
    "suave-art.com",
    # 2026-12-15 12:37 CST 轮自查补封（browser.open 实测确认）：
    # Infinite Roll（infinitroll.top）：拖动厕纸卷计米数的浏览器玩具
    # （"Drag the roll down"、只显示 0.00 m），只能玩、没有完成任务的
    # 工具功能，纯游戏按游戏口径一律拦；已混入本轮热点榜；离线验过
    # 全库 9944 条，仅命中本条，0 误伤
    "infinitroll.top",
    # Yeponit（yeponit.ai）：销售线索跟进 agent，官网明写 "`yep` CLI
    # is all you need"、须从 Codex / Claude Code 里指挥，定价页与
    # 报名全是 "Join the waitlist"，网页上没有能直接用的工具，按
    # “需要下载安装/只有营销页不收”拦；离线验过全库 9944 条，仅命中
    # 本条，0 误伤
    "yeponit.ai",
    # 2026-12-16 21:07 CST 轮自查补封（实测确认，离线验全库 8839 条
    # 各仅命中本条，0 误伤）：
    # viberpsychosis.com 是自喂式 AI 文化资讯流（模型动态、基准、八卦
    # 汇编），内容站不是工具网站
    "viberpsychosis.com",
    # murmuration.watch 是椋鸟群飞观赏模拟（随本地时间/天气变化的
    # boids 动画），只能看、没有完成任务的工具功能，纯观赏玩具一律拦
    "murmuration.watch",
    # adoptasnowman.vercel.app 是本地 AI 雪人玩具实验（WebTorrent
    # 传播的 wllama 模型），没有能输入并得到结果的工具功能
    "adoptasnowman.vercel.app",
    # hisalonapp.com 是面向理发店的 WhatsApp 预约 SaaS 服务落地页，
    # 网页上没有访客能直接用的免费工具，按服务落地页口径拦；二次
    # 生成新到混入热点榜，离线验全库 8826 条仅命中本条，0 误伤
    "hisalonapp.com",
    # 2026-12-17 16:37 CST 轮自查补封（实测确认，离线验全库 8668 条
    # 各仅命中本条，0 误伤）：
    # hellofrommyai.com 是 AI 提问展示实验站（各 AI 提一个问题供浏览，
    # 页面无输入、无能完成任务的工具功能），内容/实验站不是工具网站
    "hellofrommyai.com",
    # playmutuals.pages.dev 是每日为国家投票选“最佳朋友”的投票游戏，
    # 核心玩法是每日竞选、没有工具功能，纯游戏按游戏口径一律拦；
    # 只封该子域，不影响 pages.dev 上其他工具站
    "playmutuals.pages.dev",
    # 2026-12-17 21:07 CST 轮自查补封（实测确认，离线验全库 8689 条
    # 仅命中本条，0 误伤）：peak.unfoldml.com 是给拉取请求做自动
    # 研究实验的智能体服务，页面是 JS 空壳、无访客能直接用的浏览器
    # 工具，成品依赖连接代码仓库运行，按服务落地页口径拦；只封该
    # 子域，不影响 unfoldml.com 其他页面
    "peak.unfoldml.com",
    # 2026-12-18 02:37 CST 轮自查补封（实测确认，离线验全库 8658 条
    # 各仅命中本条，0 误伤）：
    # playdeepcut.io 是每日七题答题游戏（答案越冷门得分越高），纯游戏
    # 按游戏口径一律拦；标题门同步加 daily trivia 规则（全库命中 3 条
    # 全是每日答题纯游戏）
    "playdeepcut.io",
    # mightycamera.com 是带激光雷达与 SLAM 的无人机/机器人相机硬件
    # 产品页，卖的是实体硬件、网页上没有能直接用的工具，按硬件产品页
    # 口径拦
    "mightycamera.com",
    # shipitnext.com 是把产品发布做成共享海洋航行与排行榜的游戏化
    # 发布展示站，核心是竞逐排名、没有能完成任务的工具功能，按游戏化
    # 展示站口径拦
    "shipitnext.com",
    # 2026-12-18 05:37 CST 轮自查补封（实测确认，离线验全库 8661 条
    # 各仅命中本条，0 误伤）：
    # ratmal.app 是你画我猜纯游戏（Draw Something 复刻），没有能完成
    # 任务的工具功能，纯游戏按游戏口径一律拦
    "ratmal.app",
    # gb10.in 是 DGX Spark / GB10 机器租赁托管服务售卖页（按 INR
    # 计价出租硬件），网页上没有能直接用的工具，按硬件租赁服务页拦
    "gb10.in",
    # playcateno.com 是 Cateno 连锁反应益智游戏（受 2048 与 Threes
    # 启发），纯游戏没有能完成任务的工具功能，按游戏口径一律拦
    # （2026-12-18 11:07 CST 轮：热点榜第 3 条混入，实测确认）
    "playcateno.com",
    # 2026-12-18 19:37 CST 轮自查补封（实测确认）：layamgroup.com
    # 是全球人力外包/劳动力解决方案公司的服务落地页，网页上没有
    # 能直接用的工具，按服务公司落地页口径封整个域名
    "layamgroup.com",
    # 2026-12-19 11:07 CST 轮自查补封（实测确认，离线验全库 8658 条
    # 仅命中本条，0 误伤）：playoctet.com 是每日八轮答题纯游戏，
    # 没有能完成任务的工具功能，按游戏口径一律拦；标题门同步加
    # daily quiz 规则（全库命中 3 条全是每日答题纯游戏）
    "playoctet.com",
    # 2026-12-20 05:37 CST 轮自查补封（标题自述确认，离线验全库
    # 8682 条仅命中本条，0 误伤）：playgeofc.com 是每日地图 trivia
    # 足球俱乐部竞猜纯游戏，没有能完成任务的工具功能，按游戏口径
    # 一律拦；标题门同步放宽 daily trivia 规则为 daily 后 25 字内
    # 出现 trivia（全库命中 7 条全是每日答题纯游戏）
    "playgeofc.com",
    # 2026-12-31 22:07 CST 轮自查补封（实测确认，离线验全库 8808 条
    # 各仅命中本条，0 误伤）：newnetguard.github.io 是须在树莓派上
    # 自托管安装的家庭网络控制面板，peakable.net 是随机发现网站的
    # 目录式页面、本身不是工具，adventofpuzzles.io 是纯逻辑谜题
    # 游戏站，按自托管/目录/游戏口径一律拦
    "newnetguard.github.io",
    "peakable.net",
    "adventofpuzzles.io",
}
# 只拦根域本身（部署子域仍可收，如 *.vercel.app 上的工具）
BLOCKED_EXACT = {
    # 2027-01-02 00:37 PST / 16:37 CST 轮新到人工审补封：
    # Chatbot Release Comparison 为一页式 QA 报告、无工具控件
    "chatbot-release-comparison.usefulsmallthings.com",
    # 2027-01-01 11:07 PST / 2027-01-02 03:07 CST 轮新到 6 条
    # 人工全审补封：Ultima 1 Multiplayer 为多人纯游戏，
    # Tico 为需下载/安装的自治公司代理服务落地页
    # （下载/安装/定价信号、无浏览器即用工具），均非工具
    "ultima-1-mp.world-domination.com.au",
    "tico.dev",
    "www.tico.dev",
    # 2027-01-01 06:37 PST / 22:37 CST 轮二次生成新到 4 条
    # 人工全审补封 2 域：Heliohaul 为共享星系探索娱乐，
    # WeighMint 为食物日记应用落地页（安装信号为主、
    # 无浏览器可用工具控件），均非浏览器即用工具
    "heliohaul.com",
    "www.heliohaul.com",
    "weighmint.com",
    "www.weighmint.com",
    # 2026-12-31 10:07 PST / 2027-01-01 02:07 CST 轮新到 4 条
    # 人工全审补封 3 域：Science Signals 为每日论文资讯/
    # 订阅服务，Burn 为烧纸模拟玩具，Big Wide 为社交网络
    # 服务，均非浏览器即用工具
    "sciencesignals.com",
    "www.sciencesignals.com",
    "burn.nk412.com",
    "bigwide.net",
    "www.bigwide.net",
    # 2026-12-29 22:37 PST 轮二次生成新到 5 条补封 1 域：
    # JustFriendly 为 18+ 双人游戏站，纯游戏口径拦
    "justfriendly.app",
    "www.justfriendly.app",
    # 2026-12-29 22:37 PST 轮新到 38 条人工全审补封 7 域：
    # AI 3D Prompts 为浏览器游戏/WebGL 演示与提示词目录；
    # Quotientia 为 IQ 测评；Crewferry/LearnQuarter/Merus
    # Tracker/Voice Trio 为 SaaS 服务落地页（定价/注册信号，
    # 无即开即用工具）；LifeGuide USA 为生活指南内容站
    "ai3dprompts.com",
    "www.ai3dprompts.com",
    "brainsmate.wiki",
    "www.brainsmate.wiki",
    "crewferry.com",
    "www.crewferry.com",
    "learnquarter.com",
    "www.learnquarter.com",
    "lifeguides.vercel.app",
    "merustracker.com.br",
    "www.merustracker.com.br",
    "voicetrio.com",
    "www.voicetrio.com",
    # 2026-12-30 06:07 CST 轮新到 5 条人工全审补封 3 条：
    # givemebackmydata.com 为关闭 AI 训练/导出数据的指南链接
    # 目录页，页上无可用工具；cuebump.com 为需账号令牌并在
    # 本地编码智能体里配钩子的 API/MCP 平台，非浏览器即用；
    # chesscii.com 为键盘下棋纯游戏，按游戏口径一律拦
    "givemebackmydata.com",
    "www.givemebackmydata.com",
    "cuebump.com",
    "www.cuebump.com",
    "chesscii.com",
    "www.chesscii.com",
    # 2026-12-30 03:37 CST 轮新到 6 条人工全审补封 2 条：
    # new-year.lokenlow.com 为圣诞树装饰娱乐页，Bordawax 为
    # 专辑共识排名娱乐榜，均非可用工具，拦
    "new-year.lokenlow.com",
    "bordawax.com",
    "www.bordawax.com",
    # 2026-12-29 17:37 CST 轮新到人工审补封：Andromedus 为
    # 开源实时数据库平台落地页（自托管/API key 信号），非
    # 点开直接用的浏览器工具，整域拦
    "andromedus.dev",
    "www.andromedus.dev",
    # 2026-12-28 09:37 CST 轮二次生成释放 1 条人工审补封：
    # AI Lounge 为 AI 创始人社区/目录/资讯站（会员地图、
    # 工具目录、新闻与线下活动），非点开直接用的浏览器
    # 工具，只拦该子域
    "ai.lounge.ai",
    # 2026-12-28 09:07 CST 轮新到 7 条人工审补封 4 域：
    # zaDojo 为须接 MCP 服务器/API key 才能用的纯 MCP 平台，
    # Testsy 为须注册接入的 AI QA 智能体服务，Claudeagents
    # 为须下载安装的 Claude Code 智能体目录，GoalKicker
    # 为仅有注册入口、须连接 AI 对话的目标跟进服务落地页，
    # 均非点开直接用的浏览器工具，整域拦
    "zadojo.com",
    "www.zadojo.com",
    "testsy.dev",
    "www.testsy.dev",
    "claudeagents.co",
    "www.claudeagents.co",
    "goalkicker.app",
    "www.goalkicker.app",
    # 2026-12-25 14:37 CST 轮人工审补封 1 子域：Rome: War of
    # Empires 为浏览器 RTS 纯游戏，只拦该 surge.sh 子域
    "rome-war-of-empires.surge.sh",
    # 同轮第二批探查新到 NunchiCard 为性格测评问卷，只拦该子域
    "nunchicard.pages.dev",
    # 2026-12-24 18:37 CST 轮新到 1 条人工审补封 1 域：
    # Pgdorm 为需集成到代码中使用的 ORM 库，站点为文档/
    # 介绍页（docs/install/database 信号，无 playground/
    # 编辑器交互），非点开直接用的浏览器工具，整域拦
    "pgdorm.wergstatt.eu",
    # 2026-12-24 04:37 CST 轮新到 5 条人工审补封 1 域：
    # The Adult Science Fair 为线下创意作品科学展活动站，
    # 无工具交互界面，非点开直接用的浏览器工具，整域拦
    "adultsciencefair.org",
    "www.adultsciencefair.org",
    # 2026-12-23 22:07 CST 轮新到 11 条人工审补封 4 域：
    # GentleMail 为需部署到自有账号的自托管邮件平台、Pinnacle OS
    # 为手机操作系统、WordBlok 为类俄罗斯方块纯游戏、Twitch 为
    # 直播平台，均非点开直接用的浏览器工具，整域拦
    "gentlemail.dev",
    "www.gentlemail.dev",
    "pinnacle-os.eu",
    "www.pinnacle-os.eu",
    "wordblok.com",
    "www.wordblok.com",
    "twitch.tv",
    "www.twitch.tv",
    # 2026-12-21 10:37 CST 轮新到人工审补封 2 域：SillyBench
    # 为板球 AI 战术基准/排行（游戏化评测内容）、The Daily
    # Room 为每日密室逃脱纯游戏，均非浏览器工具，整域拦
    "sillybench.com",
    "www.sillybench.com",
    "thedailyroom.io",
    "www.thedailyroom.io",
    # 2026-12-20 15:37 CST 轮新到人工审补封 4 域：Serve and Pour
    # 为餐饮招聘与人才目录、LundProxy 为住宅代理服务、VeriCore
    # 与 Delynith x402 为纯 API/MCP 平台，均非点开直接用的
    # 浏览器工具，整域拦
    "serveandpour.com",
    "www.serveandpour.com",
    "lundproxy.com",
    "www.lundproxy.com",
    "vericoreapi.com",
    "www.vericoreapi.com",
    "x402.delynith.com",
    # 同轮二轮生成新到人工审补封 2 域：Conlavo 为自由职业
    # 交易市场、ZeroEquity 为补助与云额度目录，均非浏览器
    # 工具，整域拦
    "conlavo.com",
    "www.conlavo.com",
    "zeroequity.fund",
    "www.zeroequity.fund",
    # 2026-12-16 13:37 CST 轮人工审补封：All UGC Creators
    # （allugccreators.com）是 UGC 创作者/机构目录与雇佣市场页，
    # 点开是浏览筛选名单、不是能直接用的工具，按“不收目录页”整域拦
    "allugccreators.com",
    # 2026-12-09 08:07 CST 轮自查补封：Niklas Buschmann 个人博客
    # （niklasbuschmann.github.io），/leverage 是 2022 年“Leveraging the
    # S&P 500”博文页（带 NEXT POST / PREVIOUS POST 导航），带交互图表的
    # 文章、不是能直接用的工具，按“不收文章”拦；整站是个人博客，只拦根域
    # （与 balajsaleem.github.io 先例一致）；离线验过全库 8474 条，仅命中
    # 本条，0 误伤
    "niklasbuschmann.github.io",
    "vercel.com",
    # Codecaine：官网首页是 Mac 桌面应用营销页（主推 .dmg 下载），
    # 标题说的“AI Landing Page Builder”与实测产品（给已有代码做可视化
    # 编辑的桌面编辑器）也不符；浏览器版在 web.codecainehq.com 子域，
    # 只拦根域，子域直接被信源链到时仍可收（2026-11-16 晚间轮实测）
    "codecainehq.com",
    # 2026-11-16 晚间轮实测封禁：balajsaleem.github.io 是个人博客，
    # /weight-space-editing 是讲权重编辑研究的长文，不是能用的工具；
    # yashnandvana.in 是个人作品集主页（服务介绍 + 联系方式），不是工具；
    # xargaar-tools.com/lead-rescue 是 SaaS 等候名单营销页（留邮箱等开通），
    # 点开用不了工具本身，只有演示表单
    "balajsaleem.github.io",
    "yashnandvana.in",
    "xargaar-tools.com",
    # Tyrus：tyruslang.org 根地址是编程语言文档站（编译型语言工具链，
    # 须装 tyrus CLI 才能用），不是能直接用的工具；只拦根域，Web Playground
    # 在 playground.tyruslang.org 子域，信源直接链到时仍可收
    # （2026-11-16 23:30 轮，浏览器实测）；标题门同步加 programming language
    "tyruslang.org",
    # wheelgap：wheelgap.github.io/tracker/wheels 是 PyPI 缺失 wheels 的
    # pip 安装索引页（表格 + pip install 指令），工具本身须 pip install
    # 下载安装，不是能在浏览器里直接用的工具（2026-11-17 02:40 CST 轮实测）
    "wheelgap.github.io",
    # 2026-11-17 22:07 CST 轮实测封禁（Ignlab 大批量上新，54 条新到里
    # 抽查出 13 个泄漏，标题均不露痕迹）：
    # howtousemuse.com 是 Meta Muse 提示词与工作流指南站（内容站，不是工具）；
    # soloconsultantaiteam.com 卖 $29 付费 playbook/指南（内容站，不是工具）；
    # promptcrate.pages.dev 是 500+ AI 视频提示词库（可复制的提示词合集，
    # 内容站，不是能用的工具）；bothunt.xyz 是 Grok 机器人发现目录（目录页）；
    # releaseszn.com 是软件发版截图展示 feed（内容 feed，不是工具）；
    # desktrack.timentask.com 是员工监控桌面软件（须下载安装）；
    # peatflow.com 是 Mac 桌面截图应用（"a Mac app"）；anxinzhuan.cn 是
    # Windows/Mac/Linux/Android 离线语音转文字软件（须下载安装）；
    # sellviaapp.com 与 autologa.com.au 都是 iOS/Android 应用（应用商店）；
    # glide.work 仅限邀请、只能加等候名单（点开用不了）；remvora.com 是
    # 纪念影片定制服务预览版、明确不接单（不是自助能用的工具）；
    # openlegion.ai 是须 SDK 接入的 Agent 基础设施平台（不是点开能用的工具）
    "howtousemuse.com",
    "soloconsultantaiteam.com",
    "promptcrate.pages.dev",
    "bothunt.xyz",
    "releaseszn.com",
    "desktrack.timentask.com",
    "peatflow.com",
    "anxinzhuan.cn",
    "sellviaapp.com",
    "autologa.com.au",
    "glide.work",
    "remvora.com",
    "openlegion.ai",
    # XuTerm：移动 SSH 客户端（App Store/Google Play），不是浏览器工具；
    # 链接在 xuterm.vercel.app 子域，只拦这一个 host（2026-11-17 扩源实测）
    "xuterm.vercel.app",
    # SuperSpecs：AI Agent 纪律框架方法论站（内容站，不是能用的工具），
    # 链接在 superspecs.vercel.app 子域，只拦这一个 host（2026-11-17 扩源实测）
    "superspecs.vercel.app",
    # Fufu：Git 客户端 CLI（`ff` 命令行工具，须安装才能用），
    # tyler-johnson.github.io/fufu 是其官网/文档页，不是能直接用的工具；
    # 标题“Git client”不露安装痕迹，标题门拦不住，浏览器实测封禁
    # （2026-11-18 16:37 CST 轮）
    "tyler-johnson.github.io",
    # ClashPulse：Mihomo 桌面客户端（官网自述 "a desktop client for Mihomo"，
    # "one Go binary for Linux, macOS, and Windows"，须下载安装客户端与
    # Mihomo），不是浏览器工具；只拦这一个 host
    # （2026-11-19 07:37 CST 轮实测）
    "fishman.github.io",
    # Boo-Mas：圣诞捉鬼小游戏（"Be the Christmas spirit. Literally"，
    # 画圈点灯玩法）；游戏不是工具，只拦这一个 host
    # （2026-11-19 07:37 CST 轮实测）
    "robinduckett.github.io",
    # Anthropic and OpenAI Math Tracker：汇总 Anthropic 与 OpenAI 数学
    # 预印本/解答的追踪页（按日期并列论文链接与 PDF 直链），是内容聚合
    # feed 不是能直接用的工具（2026-11-26 16:07 CST 轮自查，本轮混进
    # 热点榜）；只拦这一个 host
    "bedolpab.github.io",
    # Kruftle：桌面磁盘清理应用（官网自述下载安装器、macOS Gatekeeper /
    # Windows SmartScreen / Linux 可执行位，须下载安装才能用），不是
    # 浏览器工具；标题“reclaim disk space with each toolchain's own
    # clean command”不露安装痕迹，标题门拦不住，浏览器实测封禁
    # （2026-11-19 10:37 CST 轮，混入热点榜第 1 位后拦下）
    "kruftle.dizitart.com",
    # 2026-11-19 20:07 CST 轮实测封禁（HN Show 新到混入热点榜）：
    # contribute.eigin.ai 是 Eigin 的投稿者招募页（“We fund
    # contributions”、公开征集 spec），不是能直接用的工具；只拦这一个
    # host，根域 eigin.ai 以后若有直接可用的工具页仍可收；
    # plazzle.netlify.app 是每日寻路解谜小游戏（纯游戏，按 11-18 以来
    # 封纯游戏的做法处理；游戏收录口径仍待用户定）
    "contribute.eigin.ai",
    "plazzle.netlify.app",
    # romantimes.eu 是罗马策略单机游戏（纯游戏，同上；20:07 CST 轮
    # 补位进热点榜后拦下）
    "romantimes.eu",
    # fireflyk64.github.io/makingtf 是 TIE Fighter 联机改造的幕后长文
    # （分 01–09 节讲内存扫描、钩子与同步设计），不是能直接玩的游戏、
    # 也不是能直接用的工具；标题不露文章痕迹，实测封禁
    # （2026-11-20 04:37 CST 轮，即 2026-11-19 12:37 PST 轮）
    "fireflyk64.github.io",
    # 2026-11-20 05:37 CST 轮实测封禁（HN Show 新到混入热点榜）：
    # mktwsk.xyz/billet 是 Billet 桌面任务管理应用的官网/下载页
    # （“For macOS, Windows, and Linux”、Download Billet），须下载安装
    # 才能用，不是浏览器里能直接用的工具；标题“6MB Task Management
    # System”不露安装痕迹，标题门与实测信号都拦不住，人工抽查封禁；
    # 该域名是作者的个人项目站，若日后其上有直接可用的网页工具需解封
    "mktwsk.xyz",
    # lavapuzzle.com 是每日解谜小游戏（纯游戏，按 11-18 以来封纯游戏的
    # 做法处理；游戏收录口径仍待用户定）
    "lavapuzzle.com",
    # 2026-11-20 09:07 PST 轮实测封禁（HN Show 新到混入热点榜）：
    # kpozin.github.io/sprawl-guard 是 Sprawl Guard 命令行工具的官网/
    # 文档页（`sprawl-guard languages`、Releases 下载），须下载安装
    # 才能用，不是浏览器里能直接用的工具；标题不露安装痕迹，
    # 标题门与实测信号都拦不住，人工抽查封禁
    "kpozin.github.io",
    # cookedyet.com 是每日猜真假照片小游戏（纯游戏，按 11-18 以来
    # 封纯游戏的做法处理；游戏收录口径仍待用户定）；链接带 www，
    # BLOCKED_EXACT 只做精确匹配，两处 host 都要写
    "cookedyet.com",
    "www.cookedyet.com",
    # 2026-11-20 09:07 PST 轮补封（08:07 PST 轮新到、混入热点榜的
    # 4 个纯游戏，上轮未拦下，本轮自查发现；均浏览器实测确认）：
    # artificialgames.online 是“每天 22 个游戏”的游戏站；
    # dailygames.today 是每日解谜/文字/地理小游戏合集（游戏目录）；
    # schottentotten.com 是 Schotten Totten 卡牌游戏在线版（对 AI/
    # 好友/同屏轮流玩）；cloudcurling.com 是在线冰壶游戏/模拟器
    # （Tutorial、Play online、Practice、Vs computer）；链接带 www
    # 的 host 也要写
    "artificialgames.online",
    "dailygames.today",
    "schottentotten.com",
    "cloudcurling.com",
    "www.cloudcurling.com",
    # 2026-11-21 00:07 PST 轮补封（旧日归档自查发现，均浏览器实测确认）：
    # anytools.world 是 AnyProfile 的产品页——免费开源防关联浏览器
    # （Mac & Windows 桌面应用，须下载安装）；beatwatcher.app 是
    # Apple Watch 心率提醒应用（须在手表上安装）；shipyardmcp.com
    # 是本地 CLI + MCP 服务器（给 Claude Code / Cursor / Codex 装
    # 的集成工具），须本地安装才能用；链接带 www 的 host 也要写
    "anytools.world",
    "beatwatcher.app",
    "shipyardmcp.com",
    "www.shipyardmcp.com",
    # 2026-11-21 09:07 PST 轮实测封禁（HN Show 新到混入热点榜，标题均不露痕迹）：
    # andrewxhill.com/frontier-model-weight-edits 是“用前沿 AI 改 0.5B
    # 模型权重做物种分类”的长篇博客文章（讲方法与实验结果），不是能直接
    # 用的工具；hubbub.page 是免费 Chrome 扩展（官网自述 "A free Chrome
    # extension"），须安装扩展才能在 HN 帖里用，不是浏览器里能直接用的
    # 工具；链接带 www 的 host 也要写
    "andrewxhill.com",
    "www.andrewxhill.com",
    "hubbub.page",
    "www.hubbub.page",
    # 2026-11-22 06:37 CST 轮实测封禁：nistivo.com 是代客训练定制 AI
    # 模型的托管服务页（"trains custom AI models for you"、按固定报价
    # 收费），点开是服务介绍 + 联系方式，不是能直接用的工具；链接带 www
    # 的 host 也要写
    "nistivo.com",
    "www.nistivo.com",
    # 2026-11-22 06:37 CST 轮时间线自查补封的纯游戏（均浏览器实测确认，
    # 按 11-18 以来封纯游戏的做法处理；游戏收录口径仍待用户定）：
    # nametheworld.starshadowx2.workers.dev 是地图问答游戏（workers.dev
    # 是共享平台，只拦这一 host）；play.outbid.sh 是诱使 AI 智能体违规
    # 付款的挑战游戏（outbid.sh 根域可能另有内容，只拦 play 子域）；
    # plazzle.netlify.app 是 PLazzle 解谜游戏的另一部署地址
    "nametheworld.starshadowx2.workers.dev",
    "play.outbid.sh",
    "plazzle.netlify.app",
    # 2026-11-22 16:37 CST 轮实测封禁（HN Show 新到混入热点榜）：
    # nitinjaiswal.com 是个人主页/人生故事站（创始人介绍、实验室
    # 全景、旅行相册、厨房实验），没有能直接用的工具；标题“My whole
    # life storytelling in this website”不露痕迹，实测封禁；链接带 www
    # 的 host 也要写
    "nitinjaiswal.com",
    "www.nitinjaiswal.com",
    # 2026-11-22 09:37 CST 轮实测封禁（HN Show 新到混入热点榜）：
    # matineegame.com 是猜电影上映年份的竞猜小游戏（纯游戏，按 11-18
    # 以来封纯游戏的做法处理；游戏收录口径仍待用户定）；链接带 www
    # 的 host 也要写
    "matineegame.com",
    "www.matineegame.com",
    # 2026-11-22 22:37 CST 轮自查补封（本轮新到、混入热点第 20）：
    # orbitlet.com 是浏览器逻辑谜题合集（数织、桥、数独、四方、数连
    # 等每日谜题），纯游戏，无工具属性，按游戏口径（纯游戏一律拦）封禁
    "orbitlet.com",
    "www.orbitlet.com",
    # 2026-11-22 16:07 CST 轮实测封禁（热点第 20，标题“Hookr MCP & Agent Tools”）：
    # hookr.fun 是 Uniswap v4 hooks 的目录+基础设施站（Discover Hooks 公开
    # 目录、Builder、SDK 与 agent/MCP 路由），按 TokLab 纯 API/MCP 平台
    # 先例封禁；站内“Open app”须接钱包做链上交易，不是点开能用的工具
    "hookr.fun",
    "www.hookr.fun",
    # 2026-11-23 00:37 CST 轮（2026-11-22 08:37 PST 轮）自查补封：
    # 20q.jordanscales.com 是 20Q 猜物游戏网站（“Think of something…”、
    # 20 问猜你想的东西），纯游戏，无工具属性，按游戏口径（纯游戏一律拦）
    # 封禁；整站只有一个游戏，只拦这一 host
    "20q.jordanscales.com",
    # 2026-11-24 07:07 CST 轮自查补封（浏览器实测确认）：
    # EERankings（eerankings.org）是电气工程研究机构排名站（按顶会论文
    # 数给院校打分、可筛地区/系别），访客只能浏览排名列表，站上没有能
    # 直接用的工具功能，是排名目录/参考站而非工具站；同已封的招聘版
    # 目录站口径处理；整站只有这一个排名，只拦这一 host
    "eerankings.org",
    # 2026-11-24 22:37 CST 轮自查补封（浏览器实测确认）：
    # Magic Carpet City（magiccarpetcity.com）是儿童向驾驶游戏，首页
    # 就是游戏主菜单（选车、START 开始驾驶、收集星星），纯游戏，按游戏
    # 口径（纯游戏一律拦）封禁；整站就是这一个游戏，只拦这一 host
    "magiccarpetcity.com",
    "www.magiccarpetcity.com",
    # 2026-11-24 22:37 CST 轮自查补封（页面实测确认）：
    # I Know Your Age（iknowyourage.com）是猜年龄的浏览器游戏（页上自写
    # “Play the viral I Know Your Age browser game”，按怀旧问答猜年龄、
    # 计分出结果），纯游戏，按游戏口径一律拦；同 Matinee、AgeGuessr
    # 先例处理；整站就是这一个游戏，只拦这一 host
    "iknowyourage.com",
    "www.iknowyourage.com",
    # 2026-11-24 22:37 CST 轮自查补封（页面实测确认）：
    # status.me 是社交状态应用，网页是手机应用的营销页（页头就是 App
    # Store / Google Play 下载徽章），须下载安装才能用，按“应用商店
    # 链接、手机应用不收”口径拦；只拦这一 host
    # 2026-11-25 02:37 CST 轮自查补封：
    # NetBeans 插件目录（plugins.netbeans.apache.org/catalogue/）是桌面
    # IDE 插件下载页：NetBeans-Native AI Agent 是 NetBeans 插件，须先装
    # NetBeans 再装插件才能用，不是点开就能在浏览器里用的工具；标题
    # “AI Agent”不露安装痕迹，标题门拦不住；整个子域都是插件目录页，
    # 只拦这一 host，不动 netbeans.apache.org 主站
    "plugins.netbeans.apache.org",
    "status.me",
    "www.status.me",
    # 2026-11-25 08:07 CST 轮自查补封（页面实测确认）：
    # Adchestra（adchestra.com）是 Google Ads MCP 服务器：网站本身只是
    # 营销页（Connect your Google marketing accounts to any AI agent、
    # $2.95/month、14 天试用），工具须在 Claude/ChatGPT 里接自定义连接器
    # 才能用，不是点开就能在浏览器里用的工具；按 Hookr/TokLab 纯 API/MCP
    # 平台先例封禁；整站就是这一个产品，只拦这一 host
    "adchestra.com",
    "www.adchestra.com",
    # 2026-11-25 17:07 CST 轮自查补封（页面实测确认）：
    # Hai（haicall.in）是电话代打 MCP 服务器：网站本身只是接入手册
    # （在 Muse/ChatGPT/Claude 里加自定义 MCP 连接器，Server URL 为
    # haicall.in/mcp），工具须在 AI 助手里接连接器才能用，不是点开就能
    # 在浏览器里用的工具；按 Hookr/TokLab/Adchestra 纯 API/MCP 平台先例
    # 封禁；整站就是这一个产品，只拦这一 host
    "haicall.in",
    "www.haicall.in",
    # 2026-11-25 17:07 CST 轮自查补封（页面实测确认）：
    # Koed（koed.ai）是 AI 助手共享记忆工具，免费版须自托管部署
    # （SELF-HOSTED Free），云端版 Coming soon，当前点开用不了工具本身，
    # 按“自托管工具不收”口径拦；整站就是这一个产品，只拦这一 host
    "koed.ai",
    "www.koed.ai",
    # 2026-11-26 03:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # upatch.dev 是“每个 CVE 的已验证缓解措施”注册表，站内条目是可下载
    # 后加载到 Linux 机器上的 BPF 程序（shirudo），网站本身只是目录/
    # 注册表，浏览器里没有任何能直接用的工具功能，按“不收目录页、
    # 下载页”标准拦；整站就是这一个注册表，只拦这一 host
    "upatch.dev",
    "www.upatch.dev",
    # 2026-11-26 11:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # tinyai.run 是微型国际象棋/将棋 AI 的公开竞技场（小引擎互相对弈、
    # 排名，可在浏览器里和 AI 下棋），核心就是下棋对弈，纯游戏，无工具
    # 属性，按游戏口径（纯游戏一律拦）封禁；“写引擎参赛”是参与游戏本
    # 身，不是工具功能；整站就是这一个竞技场，只拦这一 host
    "tinyai.run",
    "www.tinyai.run",
    # 2026-11-28 04:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # spawn.co 是游戏创作/分享平台，The Velvet Point（www.spawn.co/
    # @ilkkah/the-velvet-point）是雨夜西洋双陆棋俱乐部（和真人/AI 房主
    # 玩双陆棋、赢筹码），纯游戏，按游戏口径一律拦；标题门同步加
    # backgammon 规则；平台上全是游戏，根域与 www 一起封；
    # smartdrugs.com.br 是巴西益智药（nootropics）内容站：109 个物质
    # 档案是带来源的科普长文，首页就是档案目录，工具（剂量计算器、
    # 相互作用检查等）只是附属栏目，链到的根地址本身是内容站不是工具，
    # 按“不收文章/内容站”口径拦；整站就是这一个内容站，根域与 www
    # 一起封；sms-verification-number.com 是短信验证号租赁售卖页
    # （“Buy a phone number for SMS verification”、充值余额按条付费租
    # 20 分钟号码），点开是销售页不是能直接用的工具，按售卖页先例拦；
    # 整站就是这一个售卖服务，根域与 www 一起封
    "spawn.co",
    "www.spawn.co",
    "smartdrugs.com.br",
    "www.smartdrugs.com.br",
    "sms-verification-number.com",
    "www.sms-verification-number.com",
    # 2026-11-29 04:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # agentwitch.com 是在用户电脑后台运行的桌面应用（站方自述 "runs in
    # the background on your computer"、"on your computer"、5 分钟安装），
    # 须下载安装才能用，不是浏览器里能直接用的工具；整站就是这一个
    # 桌面应用的营销页，根域与 www 一起封；
    # ph7builder.com 是开源自托管约会软件（站方自述 "self-hosted PHP
    # software"、"run it on your infrastructure"），链到的
    # /social-dating-features 是产品功能介绍文章页；自托管工具与文章
    # 页都不收，整站都是同一款自托管软件的介绍，根域与 www 一起封
    "agentwitch.com",
    "www.agentwitch.com",
    "ph7builder.com",
    "www.ph7builder.com",
    # 2026-11-30 00:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # AlchemistAI（alchemistai.cc）是 AI 产品展示目录站（"Showcase Your
    # AI Products. Get Discovered."、48 个产品展示、分类浏览），访客只能
    # 浏览产品列表，站上没有能直接用的工具功能，按“不收目录页”口径拦；
    # 整站就是这一个目录，根域与 www 一起封
    "alchemistai.cc",
    "www.alchemistai.cc",
    # 2026-11-30 06:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Hampora AI（hamporaai.com）是自主营销操作系统营销落地页，主按钮
    # “Sign In”“Launch App”全指向 app.hamporaai.com/login 登录墙，
    # 真实应用在单独域名且须登录；站内演示只是标注“SENNA SIMULATION”
    # 的分步模拟，不是可输入自己内容真实执行的工具；其余是功能介绍、
    # 定价与预约演示，按“不收营销落地页/登录墙”口径拦；整站就是这一
    # 个产品的营销页，根域与 www 一起封
    "hamporaai.com",
    "www.hamporaai.com",
    # 2026-11-30 20:37 CST 轮热点榜自查补封（信源摘要确认）：
    # Terraria Wiki Fieldbook（terrariawiki.site）是 Terraria 游戏的
    # 粉丝自制攻略站（站方自述 "fan-made gaming blog"：配方、Boss、
    # 战利品等玩家查阅内容），是游戏指南/博客内容站，不是能直接用
    # 的工具；按“不收文章/博客”与游戏口径（纯游戏内容一律拦）封禁；
    # 整站就是这一个攻略站，根域与 www 一起封
    "terrariawiki.site",
    "www.terrariawiki.site",
    # 2026-12-02 11:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # Spend Warren Buffett Money（spendwarrenbuffettmoney.com）是
    # “花掉巴菲特 1600 亿美元”的互动花钱模拟器，站方自述 "the game
    # lets you spend Warren Buffett's money"，34 件商品点一点扣余额、
    # 导出收据 PNG；纯游戏/娱乐，没有能用来完成任务的工具功能，
    # 按游戏口径（纯游戏一律拦）封禁；整站就是这一个游戏加配套
    # 文章，根域与 www 一起封
    "spendwarrenbuffettmoney.com",
    "www.spendwarrenbuffettmoney.com",
    # 2026-12-02 19:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # MCP Station（mcpstation.net）是官方 MCP 注册表里远程服务器的
    # 目录/注册表站（47,905/50,885 个服务器可达、每日巡检、按规则排
    # 序筛选），访客只能浏览筛选服务器列表，站上没有任何能直接用的
    # 工具功能；按 Hookr 纯 MCP 平台先例与“不收目录页”标准封禁；
    # 整站就是这一个注册表，根域与 www 一起封
    "mcpstation.net",
    "www.mcpstation.net",
    # 2026-12-02 20:07 CST 轮自查补封（浏览器实测确认）：
    # MacRelay（macrelay.io）是 macOS 桌面通知中心替代应用（站方自述
    # “macOS 14 Sonoma or later”“Download it”、须 Full Disk Access 等
    # 系统权限），须下载安装才能用，不是浏览器里能直接用的工具；整站
    # 就是这一个桌面应用的营销页，根域与 www 一起封；
    # Asset Tycoon（assettycoon.com）是免费投资管理游戏（站方自述
    # “the free investing game”“It is a game”），纯游戏，按游戏口径
    # 一律拦；整站就是这一个游戏，根域与 www 一起封；
    # KeyTone（keytone.ravixstudio.com）是 macOS 菜单栏机械键盘音效
    # 应用（“Download for Mac”“Open the downloaded DMG”），须下载安装
    # 才能用；标题“Native macOS … sound app”未被标题门拦下（“macOS”
    # 后跟的不是 app 类词），标题门同步加 native + 平台规则；只拦这
    # 一个 host
    "macrelay.io",
    "www.macrelay.io",
    "assettycoon.com",
    "www.assettycoon.com",
    "keytone.ravixstudio.com",
    # 2026-12-03 10:07 CST 轮自查补封（浏览器实测确认）：
    # RivetCards（rivetcards.com）是 iPhone/iPad 离线抽认卡应用
    # （站方自述“Native for iPhone & iPad”“Scan … to install
    # RivetCards from the App Store”“Free download · Pro $14.99
    # once · iOS 17+”），须从 App Store 下载安装才能用；站上只有
    # 一个示例牌组的浏览器演示、不是工具本身，实测豁免被这句演示
    # 文案触发误放行；整站就是这一个应用的营销页，根域与 www 一起封；
    # 标题门同步加 offline + 平台规则
    "rivetcards.com",
    "www.rivetcards.com",
    # 2026-12-03 19:37 CST 轮自查补封（浏览器实测确认）：
    # Linkjob AI（linkjob.ai）是“隐形 AI 面试助手”桌面应用（站方自述
    # “Linkjob AI's desktop window”“Invisible in Dock”“Invisible in
    # Activity Monitor”、Zoom 桌面端须另行设置），须下载安装才能用，
    # 不是浏览器里能直接用的工具；且卖点是面试中绕过监考检测，属作弊
    # 工具；整站就是这一个桌面应用的营销页，根域与 www 一起封
    "linkjob.ai",
    "www.linkjob.ai",
    # 2026-12-04 04:37 CST 轮自查补封（页面实测确认）：
    # KestrelLock（kestrellock.com）是 Windows 桌面隐私工具套件
    # （站方自述“100% Offline Windows Utilities”“Pay Once, Own
    # Forever”、SoftwareApplication schema 标价 $1.99–$149），须下载
    # 安装才能用，不是浏览器里能直接用的工具；标题“Offline,
    # one-time-purchase Windows privacy utilities”里平台词与 utilities
    # 中间隔了 privacy，标题门拦不住，标题门同步加“平台 + 一词 +
    # utilities”规则；整站就是这一个桌面应用的营销页，根域与 www 一起封
    "kestrellock.com",
    "www.kestrellock.com",
    # PKU Simulator（pkusimulator.com）是北大校园写实 3D 模拟漫游
    # （“PKU Simulator 燕园情”、加载后进校园场景），是游戏/互动体验，
    # 不是能直接用的工具；按游戏口径（纯游戏一律拦）封禁；整站就是这
    # 一个模拟器，只拦这一 host
    "pkusimulator.com",
    "www.pkusimulator.com",
    # 2026-12-06 07:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Fish Wrangler（fishwrangler.com）是免费被动钓鱼闲置社交游戏
    # （站方自述 "a free to play, passive fishing game, idle game,
    # social game"，全站是钓鱼、任务、鱼种图鉴），是纯游戏、不是能
    # 直接用的工具；按游戏口径（纯游戏一律拦）封禁；本轮已混入热点榜。
    # 漏网原因：标题 "my 2008 Facebook game" 未被标题门覆盖，属语义
    # 泄漏；整站就是这一个游戏，根域与 www 一起封
    "fishwrangler.com",
    "www.fishwrangler.com",
    # 2026-12-07 12:37 CST 轮时间线自查补封（browser.open 实测确认）：
    # Beeswax（beeswax.getflourish.org）是 Android 应用（把手机变成功能机
    # 的应用锁），须经 ADB 安装并设为设备所有者才能用，站上有 Download
    # 区块与应用包签名校验，不是浏览器里能直接用的工具；按“桌面/手机
    # 应用、须下载安装的不收”封禁。漏网原因：标题 "Show HN: Effective
    # Android Dumbphone" 不露安装痕迹，实测信号也拦不住，属语义泄漏；
    # 整站就是这一个应用的落地页，封该 host
    "beeswax.getflourish.org",
    "www.beeswax.getflourish.org",
    # 2026-12-08 03:37 CST 轮热点榜/时间线自查补封（browser.open 实测确认）：
    # Rice Purity Test（puritytestlab.com）是 100 题纯洁度测试问卷
    # （校园 checklist + 五维雷达评分），属问卷/人格测试类语义泄漏，
    # 不是拿来做事的工具；整站就是各版本纯洁度测试，根域与 www 一起封；
    # 标题门同步加 "purity test" 规则（离线验过全库 8012 条，只多拦
    # 这一条，0 误伤）
    "puritytestlab.com",
    "www.puritytestlab.com",
    # 2026-12-08 03:37 CST 轮时间线自查补封（browser.open 实测确认）：
    # defyallchallenges.com 是一篇个人故事散文页（2007 年微软 T 恤上的
    # 失效 campaign 链接被作者注册），整页是叙事文章、没有能直接用的
    # 工具；按“不收文章”封禁；整站就是这一篇文章，根域与 www 一起封
    "defyallchallenges.com",
    "www.defyallchallenges.com",
    # 2026-12-08 03:37 CST 轮时间线自查补封（browser.open 实测确认）：
    # BLACKMETAL（blackmetal.tech）是“AI 工程游戏工厂”：Gigawatt、
    # Spike、Grid 等全是学工程的模拟游戏，整站是游戏目录页，没有工具
    # 属性；按游戏口径（纯游戏一律拦）封禁；标题门同步加 "sim games"
    # 规则（离线验过全库 8012 条，只多拦这一条，0 误伤）
    "blackmetal.tech",
    "www.blackmetal.tech",
    # 2026-12-08 03:37 CST 轮时间线自查补封（browser.open 实测确认）：
    # TopX.deals（topx.deals）是 X 上折扣帖的聚合前页（"a Techmeme-style
    # front page for deals trending on X"），访客只能浏览折扣资讯、点
    # 出站外购买，站上没有能直接用的工具；按“不收新闻/资讯聚合”封禁；
    # 整站就是这一个折扣前页，根域与 www 一起封；标题门同步加
    # "front page for" 规则（离线验过全库 8012 条，只多拦这一条，0 误伤）
    "topx.deals",
    "www.topx.deals",
    # 2026-12-08 03:37 CST 轮时间线自查补封（browser.open 实测确认）：
    # Goodgroup（goodgroup.team）是基于人格科学的团队角色测评产品
    # （12 分钟人格问卷 + 团队报告），属人格测试类语义泄漏，不是拿来
    # 做事的工具；整站就是这一个测评产品，根域与 www 一起封
    "goodgroup.team",
    "www.goodgroup.team",
    # 2026-12-08 12:07 CST 轮日归档自查补封（browser.open 实测确认）：
    # Comentr（comentr.com）自称社区论坛讨论站，实测首页是新闻资讯
    # 流（GVX、Bob's Burgers、微软零日等头条），访客只能浏览资讯，
    # 站上没有能直接用的工具；按“不收新闻/帖子”拦；整站就是这一个
    # 内容站，根域与 www 一起封
    "comentr.com",
    "www.comentr.com",
    # tessera-96w.pages.dev：Tessera 是 Windows/Mac 磁盘空间分析桌面
    # 应用，官网只有“Download for Windows/Mac”下载入口，工具本身须
    # 下载安装，不是能在浏览器里直接用的工具；只拦这个 pages.dev 子域
    # 名，pages.dev 上其他工具不受影响（2026-12-08 15:37 CST 轮：
    # 已混入当日时间线，实测确认）
    "tessera-96w.pages.dev",
    # Keyframes：getkeyframes.com 是付费视频剪辑包售卖页（Shop Now、
    # $99/$199、“One-time, download instantly”“Everything in one
    # download”），卖的是下载文件包，点开没有能直接用的工具；须配合
    # Claude Code/Codex 在本地用，本身也不是浏览器工具（2026-12-08
    # 18:37 CST 轮，browser.open 实测确认；已混入当日热点榜）
    "getkeyframes.com",
    # SourceForge 是开源项目下载/文件托管站，链过去就是下载页不是在线
    # 工具（2026-12-16 06:07 CST 轮 SMLX 漏进热点榜；全库仅 2 条均为
    # projects 下载页，0 误伤）
    "sourceforge.net",
    # FilmElo 是电影 Elo 投票排名娱乐站，投票改排名、无完成任务的
    # 工具功能（2026-12-29 09:07 CST 轮新到 4 条人工全审补封）
    "filmelo.com",
    # TradeLog 是 MT5 交易锁定应用落地页（2026-12-30 17:37 CST 轮新到人工审：下载/登录/SaaS 信号、无浏览器可用工具）
    "tradelog.ai",
}
# 精确链接封禁（只拦这一条完整链接，不拦整个域名；与 BLOCKED_EXACT
# 按 host 封禁不同，这里是按 norm_link 后的完整链接精确匹配）：
# Temporaland：https://margeux.com/temporaland/login.html 是 Margeux
# 的多人协作画布登录页，2026-11-19 轮次实测为内容很薄的登录页、暂留
# 观察，2026-11-21 复查返回 410 Gone，链接已死；margeux.com 首页
# 本身正常，Margeux 工具（margeux.com/studio.html）仍可收，所以只拦
# 这一条链接，绝不封 margeux.com 整个域名
BLOCKED_URLS = {
    # 2027-01-02 00:07 PST / 16:07 CST 轮 Ignlab 批量新到 36 条
    # 人工全审补封 2 条精确链接：Koban Cloud 为无输入控件的
    # 产品落地页、Micul Crescător 孵化页无计算控件属指南内容，
    # 均非浏览器即用工具；所在域名其余页面不封
    "https://koban.com/product/cloud",
    "https://koban.com/product/cloud/",
    "https://miculcrescator.ro/ghid/calculator-si-tabel-de-incubatie",
    "https://miculcrescator.ro/ghid/calculator-si-tabel-de-incubatie/",
    # 2027-01-01 13:07 PST / 2027-01-02 05:07 CST 轮新到 1 条
    # 人工审补封精确链接：A 90s 16-Bit Arcade Hockey Game
    # 为街机曲棍球纯游戏，按游戏口径一律拦；只拦链接不封域，
    # 标题门同步加 arcade…game 规则
    "https://crossbarlegends.com",
    "https://crossbarlegends.com/",
    # 2027-01-01 12:07 PST / 2027-01-02 04:07 CST 轮新到 1 条
    # 人工审补封精确链接：Explore New York City in Lego 为
    # 画布探索可视化页、无输入控件，非浏览器即用工具；
    # 所在域名其余页面不封
    "https://brandonbarker.me/brick-nyc",
    "https://brandonbarker.me/brick-nyc/",
    # 2027-01-01 11:07 PST / 2027-01-02 03:07 CST 轮新到 6 条
    # 人工全审补封 2 条精确链接：Swiss Quiz 为答题纯游戏，
    # KWOP 为让猫四脚落地的纯游戏，按游戏口径一律拦；
    # 所在域名其余页面不封
    "https://play.nakarmamana.ch/s/26",
    "https://play.nakarmamana.ch/s/26/",
    "https://specr.net/kwop",
    "https://specr.net/kwop/",
    # 2027-01-02 01:08 CST 主聊补轮补封 6 条（精确链接）：
    # xoenglish 每日听力测试、Conc.social 跳跃游戏、
    # Minecraft PE 网页移植纯游戏、PlumaMap 鸟类迁徙
    # 图鉴查看页、Big Dill 匹克球游戏、ReportDesk
    # Starter 服务落地页，均非工具
    "https://www.xoenglish.com/daily",
    "https://www.xoenglish.com/daily/",
    "https://conc.social",
    "https://conc.social/",
    "https://mcpe.continualmi.com",
    "https://mcpe.continualmi.com/",
    "https://plumamap.com",
    "https://plumamap.com/",
    "https://playbigdill.com",
    "https://playbigdill.com/",
    "https://reportdeskstudio.co.uk",
    "https://reportdeskstudio.co.uk/",
    # 2027-01-01 08:07 PST / 2027-01-02 00:07 CST 轮新到 3 条人工全审
    # 补封 2 条精确链接：Pricebilt Proxy 为 webhook 存储/重试/重放
    # 服务落地页（无输入控件、定价/订阅/控制台信号），Whimsy
    # archive 为文学书籍档案浏览站（archive/browse 信号为主），
    # 均非浏览器即用工具；只拦链接不封域
    "https://ac32c3d90dddc99b1cd44dd87cd6141e.conew.app/proxy",
    "https://ac32c3d90dddc99b1cd44dd87cd6141e.conew.app/proxy/",
    "https://whimsy.fm/archive",
    "https://whimsy.fm/archive/",
    # 2027-01-01 06:37 PST / 22:37 CST 轮新到 4 条人工全审
    # 补封 1 条精确链接：katelabs replay 为黑客事件新闻回放
    # 内容页，非浏览器即用工具；只拦链接不封域
    "https://katelabs.io/replay",
    "https://katelabs.io/replay/",
    # 2027-01-01 05:07 PST / 21:07 CST 轮新到 36 条人工全审
    # 补封 1 条精确链接：Rayter Dental Mini 为小型牙科诊所
    # 云端执业管理 SaaS 落地页，非浏览器即用工具；只拦链接
    "https://rayter.group/dental-mini",
    "https://rayter.group/dental-mini/",
    # 2027-01-01 04:37 PST / 20:37 CST 轮新到 1 条人工审补封
    # 精确链接：ai-world-generator 页无输入/上传/canvas 控件，
    # walk/game/explore 信号为主，为图片世界漫游探索/营销页，
    # 非浏览器即用工具；根站有真实工具信号，只拦链接不封域
    "https://thecreativestudio.live/ai-world-generator",
    # 2027-01-01 19:38 CST 主聊补轮补封 1 条（精确链接）：
    # EquipSetu 为建筑设备租赁 marketplace，非工具
    "https://equipsetu.co.in/search",
    "https://equipsetu.co.in/search/",
    # 2027-01-01 00:07 PST / 16:07 CST 轮新到 11 条人工全审
    # 补封 2 条精确链接：ZipTwig 为自托管短链（标题明示
    # self-hosted）、Xiaomi-Robotics-2 为机器人产品展示页，
    # 均非浏览器即用工具；只拦链接，不封域名
    "https://ziptwig.github.io",
    "https://ziptwig.github.io/?ref=producthunt",
    "https://ziptwig.github.io?ref=producthunt",
    "https://robotics.xiaomi.com/xiaomi-robotics-2.html",
    "https://robotics.xiaomi.com/xiaomi-robotics-2.html?ref=producthunt",
    # 2026-12-31 15:37 PST / 2027-01-01 07:37 CST 轮新到 2 条
    # 人工全审补封 2 条精确链接：Peace-keeping at speed 为
    # Vulkan 程序化世界游戏/演示页（game/photo/tour 信号）、
    # Interactive Ramayana Exploration 为史诗互动探索内容站
    # （JS 空壳、无工具控件信号），均非浏览器即用工具；
    # 只拦链接，不封域名
    "https://axelhj.github.io/site/index.html",
    "https://theramayana.app",
    "https://theramayana.app/",
    # 2026-12-31 14:37 PST / 2027-01-01 06:37 CST 轮新到 3 条
    # 人工全审补封 2 条精确链接：Code Clash 为编程语言
    # 格斗纯游戏（canvas、game/level/challenge/score 信号）、
    # richardberwick.com/fun 为鸭子互动玩具页（game/play
    # 信号、无工具控件），均非工具；只拦链接，不封域名
    "https://tesserula.github.io/code-clash/?lang=en",
    "https://tesserula.github.io/code-clash?lang=en",
    "https://tesserula.github.io/code-clash",
    "https://richardberwick.com/fun",
    # 2026-12-31 11:37 PST / 2027-01-01 03:37 CST 轮新到 2 条
    # 人工全审补封 1 条精确链接：3D 共享新年树与贺卡为
    # 互动祝福体验页，非工具；只拦这一条链接，不封整个域名
    "https://newyearcard.app",
    "https://newyearcard.app/",
    # 2026-12-31 11:07 PST / 2027-01-01 03:07 CST 轮新到 2 条
    # 人工全审补封 1 条精确链接：Wrong Number 为拨号玩具页，
    # 纯娱乐玩具非工具；只拦这一条链接，不封整个域名
    "https://onepagetoys.com/toys/wrong-number",
    "https://onepagetoys.com/toys/wrong-number/",
    # 2026-12-31 10:07 PST / 2027-01-01 02:07 CST 轮新到 4 条
    # 人工全审补封 1 条精确链接：新年许愿点亮为互动祝福页，
    # 非工具；只拦这一条链接，不封整个域名
    "https://anikalplabs.vercel.app/wish",
    "https://anikalplabs.vercel.app/wish/",
    # 2026-12-31 21:08 CST 主聊补轮补封 3 条（精确链接）：
    # EventMy 为活动发现服务、Pixel Mystery 为陌生人协作
    # 揭图社交游戏、Firefox Reader View 为 Mozilla 支持
    # 文章，均非浏览器即用工具
    "https://eventmy.com",
    "https://eventmy.com/",
    "https://pixel-mystery.pixel-mystery.workers.dev",
    "https://pixel-mystery.pixel-mystery.workers.dev/",
    "https://support.mozilla.org/en-US/kb/firefox-reader-view-clutter-free-web-pages",
    # 2026-12-31 03:37 PST / 19:37 CST 轮新到 5 条人工全审
    # 补封 2 条精确链接：systems-thinking 为交互式系统思维
    # 教程内容页（chapter/lesson 信号），非工具；Chiptunes
    # 产品页无可用工具控件、仅产品介绍与下载信号，非即用工具
    "https://erkanerol.github.io/systems-thinking",
    "https://erkanerol.github.io/systems-thinking/",
    "https://companycompany.company/products/chiptunes",
    "https://companycompany.company/products/chiptunes/",
    # 2026-12-31 01:37 PST / 17:37 CST 轮新到 2 条人工全审
    # 补封 1 条精确链接：health.vavusai.com/discoveries 为疾病
    # 档案资料归档浏览页（search/browse/archive/download 信号），
    # 内容归档非浏览器即用工具
    "https://health.vavusai.com/discoveries",
    "https://health.vavusai.com/discoveries/",
    # 2026-12-30 22:37 PST / 12-31 14:37 CST 轮：Speka 为
    # Windows 桌面听写翻译应用，需下载安装，精确链接封禁
    "https://studios.web.id/speka",
    "https://studios.web.id/speka/",
    # 2026-12-30 15:37 PST / 12-31 07:37 CST 轮新到 4 条人工全审
    # 补封 1 条精确链接：Museum of Ancient Software Engineering
    # 为交互式博物馆展览页（tour/walk/photo 信号），内容展览非工具；
    # 同轮 hackaday.io 硬件项目页已整域封禁（项目帖目录，非工具站）
    "https://greenere.github.io/mase",
    "https://greenere.github.io/mase/",
    # 2026-12-30 14:37 PST / 12-31 06:37 CST 轮新到 5 条人工全审
    # 补封 1 条精确链接：Clarena 为记忆、推理、练耳与心算练习
    # 游戏（game/play 信号占主导），纯练习游戏非工具
    "https://clarena.app",
    "https://clarena.app/",
    # 2026-12-30 08:07 PST / 12-31 00:07 CST 轮新到 4 条人工全审
    # 补封 2 条精确链接：hellojomp 该页为 SDF 虫战游戏/模拟演示、
    # groupchatshowdown 该页为猜朋友的 gzip 对决纯游戏，均非工具
    "https://hellojomp.com/sdf",
    "https://hellojomp.com/sdf/",
    "https://groupchatshowdown.com/gzip",
    "https://groupchatshowdown.com/gzip/",
    # 2026-12-30 22:49 CST 主聊补轮补封 2 条（精确链接）：
    # CloseLink 为签约收款服务 demo、Shelter Ready Weather
    # 为天气预警查看页，均无浏览器即用的工具功能
    "https://usecloselink.com/demo",
    "https://usecloselink.com/demo/",
    "https://shelterreadyweather.com",
    "https://shelterreadyweather.com/",
    # 2026-12-30 06:07 PST / 22:07 CST 轮新到 9 条人工全审补封
    # 2 条精确链接：rightsatlas 该页为公有领域影片数据集列表、
    # gyani 该页为印中对比数据故事，均非工具，只拦链接不封域名
    "https://rightsatlas.net/entering-public-domain-2027",
    "https://rightsatlas.net/entering-public-domain-2027/",
    "https://gyani.net/india-v-china",
    "https://gyani.net/india-v-china/",
    # 2026-12-29 22:37 PST 轮二次生成：SamePlanet 为每日
    # 挑战游戏，精确链接封禁
    "https://sameplanet-challenge.modernant64.chatgpt.site",
    "https://sameplanet-challenge.modernant64.chatgpt.site/",
    # 2026-12-29 22:37 PST 轮：Switchyard Glass 为游戏音效
    # 猜谜纯游戏/测验，精确链接封禁
    "https://switchyard-glass.amicablebuddy5.chatgpt.site/challenge",
    "https://switchyard-glass.amicablebuddy5.chatgpt.site/challenge/",
    # 2026-12-29 16:07 PST 轮新到 3 条人工全审补封 2 条精确
    # 链接：Falling Sand 为沙粒模拟玩具（纯游戏口径，只拦
    # 这一条、不封 geopatternlab.com 工具站）；HF Space 为
    # 小模型生成演示页，非可用工具
    "https://geopatternlab.com/tools/falling-sand",
    "https://geopatternlab.com/tools/falling-sand/",
    "https://huggingface.co/spaces/jrvr16f84/onb-blood-hotswap-space",
    "https://huggingface.co/spaces/jrvr16f84/onb-blood-hotswap-space/",
    # 2026-12-29 15:07 PST 轮：zero-csharp/beacon 为 1,579 字节
    # WASM 技术演示页（单 canvas、无输入/工具功能），非可用工具，
    # 精确链接封禁，不封 onurgumus.github.io 整个域名
    "https://onurgumus.github.io/zero-csharp/beacon",
    "https://onurgumus.github.io/zero-csharp/beacon/",
    # 2026-12-29 13:07 PST 轮：AegisAgent 为 AI 智能体防火墙
    # API/SDK 接入型服务（api_key/sdk/docker/定价信号，无
    # demo/playground），非浏览器即用工具，精确链接封禁
    "https://agent-trust-gateway.onrender.com",
    "https://agent-trust-gateway.onrender.com/",
    # 2026-12-30 04:38 CST 主聊补轮补封 5 条（精确链接）：
    # Proofsheet 为开源智能体视频编辑（需本地运行）、
    # Atewithme 为饮食日记 demo、mathy.game 为数学地图
    # 展示、brian.nyc 为假游戏机个人站、helike.io 为
    # 进化纯游戏
    "https://proofsheet.cc",
    "https://proofsheet.cc/",
    "https://atewithme-demo.netlify.app/entries.html",
    "https://mathy.game/math-map",
    "https://mathy.game/math-map/",
    "https://brian.nyc",
    "https://brian.nyc/",
    "https://helike.io",
    "https://helike.io/",
    # 2026-12-29 09:37 PST 轮：Lidar cities 为美国市中心 3D 模型展示页，无可用工具功能，精确链接封禁
    "https://projects.brethorsting.com/city-models",
    "https://projects.brethorsting.com/city-models/",
    # 2026-12-30 00:38 CST 主聊补轮补封 5 条（精确链接）：
    # viahorizon 为地块 Lidar 渲染展示、gamingcouch 为派对
    # 游戏、yoohoo.stream 为网页变房间的趣味站、dayeye.dev
    # 为 vibe coding 落地页、Balfolk Molecules 为舞蹈可视化
    "https://viahorizon.com/?lang=en&mtm_source=hackernews&mtm_medium=showhn&mtm_campaign=launch2026",
    "https://viahorizon.com",
    "https://viahorizon.com/",
    "https://play.gamingcouch.com",
    "https://play.gamingcouch.com/",
    "https://yoohoo.stream",
    "https://yoohoo.stream/",
    "https://dayeye.dev",
    "https://dayeye.dev/",
    "https://p.migdal.pl/balfolk-molecules",
    "https://p.migdal.pl/balfolk-molecules/",
    # 2026-12-29 23:37 CST 轮新到 9 条人工全审补封 4 条（精确链接）：
    # Last Plug 为恐怖纯游戏、Marbaze 为每日弹珠迷宫纯游戏、
    # Windows 3.1 为系统移植演示、SysLounge demo 为系统监控演示页，
    # 均非浏览器即用的做事工具；标题门同步加 horror game 规则
    "https://bhavye2003developer.github.io/Last-Plug",
    "https://bhavye2003developer.github.io/Last-Plug/",
    "https://marbaze.com",
    "https://marbaze.com/",
    "https://john-leitch.github.io/win31.html",
    "https://pherrite.com/syslounge/demo",
    "https://pherrite.com/syslounge/demo/",
    # 2026-12-29 22:07 CST 轮新到 4 条人工全审补封 2 条（精确链接）：
    # Pimple Popper 为纯游戏；NexaPilot demo 为 B2B 服务演示页，
    # 同域名下另有可用工具，故只拦这两条链接
    "https://pimple-popper.netlify.app",
    "https://pimple-popper.netlify.app/",
    "https://nexapilot.xyz/demo",
    "https://nexapilot.xyz/demo/",
    # 同轮二次生成新到 5 条补封 1 条：foxmot 为每日单词折叠
    # 益智纯游戏，非工具
    "https://foxmot.com",
    "https://foxmot.com/",
    # 2026-12-29 19:08 CST 主聊补轮补封 1 条（精确链接）：
    # Moving Math 为可交互的数学讲解演示页，非做事工具
    "https://moving-math.pjstack.dev",
    "https://moving-math.pjstack.dev/",
    # 2026-12-29 16:08 CST 主聊补轮补封 2 条（精确链接）：
    # Dinghy Chat 为聊天服务、Vessel 为 JS 框架落地页，
    # 均无浏览器即用的工具功能
    "https://dinghy.chat/?ref=producthunt",
    "https://dinghy.chat",
    "https://dinghy.chat/",
    "https://vesseljs.com/?ref=producthunt",
    "https://vesseljs.com",
    "https://vesseljs.com/",
    # 2026-12-29 14:37 CST 轮新到 31 条人工全审补封 2 条
    # （精确链接）：basifulgames.com/hauntedlife.html 为
    # 真人恐怖纯游戏、basifulgames.com/product 的 Lecturack
    # 为游戏商店产品 listing 页，均非浏览器即用工具本身；
    # 只拦这两条链接，不封整个域名
    "https://www.basifulgames.com/hauntedlife.html",
    "https://www.basifulgames.com/product?id=4DwGKLGPQh",
    # 2026-12-29 09:07 CST 轮新到 4 条人工全审补封 1 条
    # （精确链接）：fclairamb.github.io/vortex-go/rust.html 为
    # Go 列式文件格式库与 Rust 实现的对比/文档页，需在本地
    # 项目集成，非浏览器即用工具；只拦这一条链接
    "https://fclairamb.github.io/vortex-go/rust.html",
    # 2026-12-29 08:07 CST 轮新到 4 条人工全审补封 1 条
    # （精确链接）：gamecube.guide/explore 为 GameCube
    # 3D 拆解展示/指南页，无完成任务的工具功能；只拦这
    # 一条链接，不封整个域名
    "https://gamecube.guide/explore",
    "https://gamecube.guide/explore/",
    # 2026-12-29 05:07 CST 轮新到 5 条人工全审补封 2 条（精确链接）：
    # maratmingazov.github.io/conway-village 为 Conway 生命游戏
    # 村庄模拟、yacht-simulator.up.railway.app 为游艇驾驶 3D
    # 模拟练习，均为纯游戏/模拟体验，非浏览器即用工具；
    # 只拦这两条链接，不封整个域名
    "https://maratmingazov.github.io/conway-village",
    "https://maratmingazov.github.io/conway-village/",
    "https://yacht-simulator.up.railway.app",
    "https://yacht-simulator.up.railway.app/",
    # 2026-12-29 02:37 CST 轮新到 3 条人工全审补封 1 条（精确链接）：
    # getsonar.report/tree 为陌生人协作装饰圣诞树的娱乐体验页，
    # 非工具；只拦这一条链接，不封整个域名
    "https://getsonar.report/tree",
    "https://getsonar.report/tree/",
    # 2026-12-29 01:07 CST 轮积压释放补封 2 条（精确链接）：
    # cavern.xccvlabs.com 为与 LLM 竞速的网格世界游戏实验页，
    # lukasschwab.me/glint 为 Go linter 库的介绍文章（需在
    # 本地项目中集成），均非浏览器即用工具
    "https://cavern.xccvlabs.com",
    "https://cavern.xccvlabs.com/",
    "https://lukasschwab.me/glint",
    "https://lukasschwab.me/glint/",
    # 2026-12-29 01:11 CST 主聊接管补封 4 条（精确链接）：
    # cavern.xccvlabs.com 为网格世界竞速游戏，Glint 为需
    # 本地运行的 lint 工具介绍页，Webnerd Reader 为 RSS
    # 阅读器，Referencer 为产品拆解内容浏览，均非即用工具
    "https://cavern.xccvlabs.com",
    "https://cavern.xccvlabs.com/",
    "https://lukasschwab.me/glint",
    "https://lukasschwab.me/glint/",
    "https://webnerd.ai",
    "https://webnerd.ai/",
    "https://referencer.io",
    "https://referencer.io/",
    # 2026-12-29 00:37 CST 轮（08:37 PST 生成、09:07 PST 轮补完审计）
    # 人工补封 2 条（精确链接）：talker.work 为可玩的 The Swimmer
    # 戏仿纯游戏，thomasmcgee.co 为个人网站改成的 3D 冒险游戏，
    # 均按纯游戏口径拦，非浏览器即用工具
    "https://talker.work",
    "https://talker.work/",
    "https://www.thomasmcgee.co",
    "https://www.thomasmcgee.co/",
    # 2026-12-28 22:37 CST 轮人工补封 2 条（精确链接）：
    # Blackwell SciML Atlas 为基准结果图谱展示页（无交互
    # 元素、链向仓库），Do you feel free using AI 为问卷式
    # 互动页，均非浏览器即用工具
    "https://zuhalsicimkaradavut.com/blackwell-atlas",
    "https://zuhalsicimkaradavut.com/blackwell-atlas/",
    "https://youpaywhodecides.alperugurcan.workers.dev",
    "https://youpaywhodecides.alperugurcan.workers.dev/",
    # 2026-12-28 21:37 CST 轮人工补封 2 条（精确链接）：
    # flights.iskan.ai 为浏览器飞行模拟纯游戏，按纯游戏口径
    # 拦；fast-qr.app/learn 页为二维码加 Logo 指南文章，
    # 非工具本身（fast-qr.app 工具站本身不封）
    "https://flights.iskan.ai",
    "https://flights.iskan.ai/",
    "https://fast-qr.app/learn/qr-code-with-logo",
    "https://fast-qr.app/learn/qr-code-with-logo/",
    # 2026-12-28 21:07 CST 轮人工补封 1 条（精确链接）：
    # 智能体工厂直播展示页，页面无交互元素，不是浏览器里
    # 能直接用的工具；只拦该隧道链接
    "https://fct-npzfc2z2.tunn.rocks",
    "https://fct-npzfc2z2.tunn.rocks/",
    # 2026-12-28 19:07 CST 轮人工补封 1 条（精确链接）：
    # Ember 为合作生存纯游戏，按纯游戏口径拦；只拦该链接
    "https://xmas2026.camplight.net/ember",
    "https://xmas2026.camplight.net/ember/",
    # 2026-12-28 18:07 CST 轮人工补封 1 条（精确链接）：
    # Fabr 为 AI 记忆基准成绩展示页，页面无交互元素、仅链向
    # 仓库，不是浏览器里能直接用的工具
    "https://team-fabr.github.io/fabr",
    "https://team-fabr.github.io/fabr/",
    # 2026-12-28 17:08 CST 主聊补轮二次生成释放补封 1 条：
    # Couples Quiz 为情侣问卷测评，按问卷类口径拦
    "https://couplesquiz.co",
    "https://couplesquiz.co/",
    # 2026-12-28 17:08 CST 主聊补轮人工补封 4 条（精确链接）：
    # battle.anakos.net 为编程智能体擂台游戏，惠州建筑数字
    # 博物馆为 3D 展览体验页，Tool Directory AI 为工具目录站，
    # Berkelana PLUS 为游戏路线查找，均无直接可用的工具功能
    "https://battle.anakos.net",
    "https://battle.anakos.net/",
    "https://huizhou-museum.427795.xyz",
    "https://huizhou-museum.427795.xyz/",
    "https://tooldirectoryai.com",
    "https://tooldirectoryai.com/",
    "https://berkelanagame.com/ms/berkelana-plus",
    "https://berkelanagame.com/ms/berkelana-plus/",
    # 2026-12-28 14:37 CST 轮二次生成释放补封 1 条：Vera 为
    # AI 接待/销售服务落地页；只拦该链接不封父域
    "https://businessinteldna.com/vera",
    "https://businessinteldna.com/vera/",
    # 2026-12-28 14:37 CST 轮人工补封 4 条（精确链接）：
    # Afterparty 为解谜游戏、HasenChat Games 为游戏集合、
    # Coach Desk 主交付为 Excel 工作簿需下载、ChairRelay 为
    # 理发店管理 SaaS 落地页；只拦该链接不封父域
    "https://scherer-studio-games.jubilantpeanut64.chatgpt.site/afterparty",
    "https://scherer-studio-games.jubilantpeanut64.chatgpt.site/afterparty/",
    "https://hasenchat.com/games",
    "https://hasenchat.com/games/",
    "https://coach-desk-tracker.fizzystone513.chatgpt.site",
    "https://coach-desk-tracker.fizzystone513.chatgpt.site/",
    "https://chairrelay.toastychime9.chatgpt.site",
    "https://chairrelay.toastychime9.chatgpt.site/",
    # 2026-12-28 04:07 CST 轮人工补封 1 条（精确链接）：
    # Noto Sans Markdown 字体页主交付为可下载字体文件、需安装
    # 才能使用，页内打字区只是字体演示，按需下载安装口径拦；
    # 只拦该链接不封父域
    "https://krzyzanowskim.com/notosans-markdown",
    "https://krzyzanowskim.com/notosans-markdown/",
    # 2026-12-28 06:07 CST 轮人工补封 1 条（精确链接）：
    # OCR engine evaluation 为 OCR 模型基准结果查看页，访客
    # 无可处理自己内容的工具功能，按基准报告页口径拦；只拦
    # 该链接不封父域，标题门同步加 benchmarking 规则
    "https://ilsilfverskiold.github.io/ocr-engine-evaluation",
    "https://ilsilfverskiold.github.io/ocr-engine-evaluation/",
    # 2026-12-28 03:07 CST 轮人工补封 1 条（精确链接）：
    # 2026 AI Wrapped 为 AI 年度事件交互日历内容页，无点开能
    # 直接用的工具功能，按内容页口径拦；只拦该链接不封父域
    "https://wrapped2026.artfish.ai",
    "https://wrapped2026.artfish.ai/",
    # 2026-12-28 01:53 CST 主聊补轮人工补封 3 条（精确链接）：
    # escape.tenetsecurity.ai 为沙箱 CTF 挑战游戏，prance.party
    # 为 3D 时装秀娱乐页，cons-cat-apply.com 为 ECL 编程语言
    # 主页，均无点开能直接用的工具功能，按纯游戏/娱乐/语言
    # 主页口径拦
    "https://escape.tenetsecurity.ai",
    "https://escape.tenetsecurity.ai/",
    "https://prance.party",
    "https://prance.party/",
    "https://cons-cat-apply.com",
    "https://cons-cat-apply.com/",
    # 2026-12-28 00:37 CST 轮人工补封 2 条（精确链接）：The
    # Colophon 为网页设计/字体/工具的精选收藏目录（entry 条目页），
    # GameHunt 为 AI 做的浏览器游戏集合，均无点开能直接用的工具
    # 功能，按目录/纯游戏口径拦
    "https://thecolophon.com",
    "https://thecolophon.com/",
    "https://gamehunt.lol",
    "https://gamehunt.lol/",
    # 2026-12-27 23:37 CST 轮人工补封 1 条（精确链接）：
    # Enterprise-D 为 3D 漫游体验页，无工具功能；只拦该链接，
    # 不封父域
    "https://christian-stangier.com/tng/walk",
    "https://christian-stangier.com/tng/walk/",
    # 2026-12-27 22:37 CST 轮人工补封 3 条（精确链接）：Chess in
    # the Park 为纯象棋游戏；Prune 的 case-studies 为案例/内容页，
    # 本体是需安装的包与需登录的独立应用；Open 3D London 为在
    # 伦敦 3D 模型里步行/驾驶/飞行的漫游体验页，均无点开能直接
    # 用的工具功能，按游戏/内容/体验口径拦
    "https://chess-in-the-park.crisp-rain-5916.chatgpt.site",
    "https://chess-in-the-park.crisp-rain-5916.chatgpt.site/",
    "https://prune-agents.vercel.app/case-studies",
    "https://prune-agents.vercel.app/case-studies/",
    "https://open-3d-london.maxharrison.me",
    "https://open-3d-london.maxharrison.me/",
    # 2026-12-27 21:37 CST 轮人工补封 1 条（精确链接）：Tapeclub
    # 为与陌生人配对、互换一首歌并互相打分的社交游戏，无工具
    # 功能，按游戏/语义口径拦
    "https://tapeclub.vercel.app",
    "https://tapeclub.vercel.app/",
    # 2026-12-27 12:37 CST 轮人工补封 2 条（精确链接）：UnitySvc
    # 为小额服务集市、LabStock 为二手实验室设备集市，均只有浏览/
    # 搜索/筛选与交易，没有点开能直接用的工具功能，按 marketplace
    # 目录口径拦（与 trillionagent.com、perit.ai 同类）
    "https://unitysvc.com",
    "https://unitysvc.com/",
    "https://www.labstock.shop",
    "https://www.labstock.shop/",
    # 2026-12-27 07:07 CST 轮人工补封 1 条（精确链接）：PolymerVCS
    # 为面向游戏开发的版本控制软件，站点为下载/文档落地页、无
    # 浏览器内可用工具，按下载安装口径拦
    "https://polymervcs.com",
    "https://polymervcs.com/",
    # 2026-12-26 22:37 CST 轮人工补封 3 条（精确链接）：Last Page
    # 为笔记本场景火柴人纯游戏，Otomo 为合作演奏纯游戏（非音乐
    # 制作工具），Is it Skynet yet 为 AI 意识互动挑战页，均无工具
    # 功能，按游戏/语义口径拦；ionstage.org 不整域封
    "https://last-page-game.vercel.app",
    "https://last-page-game.vercel.app/",
    "https://www.ionstage.org/otomo",
    "https://www.ionstage.org/otomo/",
    "https://is-it-skynet-yet.pages.dev",
    "https://is-it-skynet-yet.pages.dev/",
    # 2026-12-26 21:37 CST 轮人工补封 2 条（精确链接）：Centre
    # Stage 为浏览器 3D 摄像头网球纯游戏，Hammer Time 为砸
    # 玻璃器皿解压纯游戏/玩具，均无工具功能，按游戏口径拦；
    # darzini.com 与 muv.io 不整域封
    "https://centercourt.darzini.com",
    "https://centercourt.darzini.com/",
    "https://muv.io/hammer", "https://muv.io/hammer/",
    # 2026-12-27 04:07 CST 轮人工补封 1 条（精确链接）：2006 年
    # 手机购物时光机为怀旧互动体验/模拟游玩，无工具功能，按游戏
    # 口径拦；labs.jessylin.com 不整域封
    "https://labs.jessylin.com/iphone",
    "https://labs.jessylin.com/iphone/",
    # 2026-12-26 18:37 CST 轮人工补封 8 条（精确链接）：设计工作室
    # 作品集/下载套件、互动故事游玩、游戏目录、职位目录、UI 画廊
    # 下载源码、AI 辅导服务目录，以及无可用工具输入的沙龙/车队
    # SaaS 定价落地页，均非点开即用的工具
    "https://laura-design-ferro.framer.website",
    "https://laura-design-ferro.framer.website/",
    "https://spicastories.com", "https://spicastories.com/",
    "https://webgameradar.com", "https://webgameradar.com/",
    "https://roleglass.com", "https://roleglass.com/",
    "https://appdiscount.ru/en/ui", "https://appdiscount.ru/en/ui/",
    "https://aiexpert.fun", "https://aiexpert.fun/",
    "https://chairbeat.com", "https://chairbeat.com/",
    "https://fleetin.ai", "https://fleetin.ai/",
    # 同轮第二次生成新到再补封 4 条：人机交互博客、找隐藏角色的
    # 圣诞小镇纯游戏、BodytypeMBTI 测评、Yaadify 摄影服务页
    "https://trimroder.net/sv", "https://trimroder.net/sv/",
    "https://christmas.artconnects.club",
    "https://christmas.artconnects.club/",
    "https://sscalestudio.com/en", "https://sscalestudio.com/en/",
    "https://www.yaadify.com/plan", "https://www.yaadify.com/plan/",
    # 2026-12-26 08:37 CST 轮人工补封 1 条（精确链接）：
    # Dex Defense 为像素塔防纯游戏（兼 Android 版），非工具，
    # 按游戏口径一律拦；gamercity.io 不整域封
    "https://gamercity.io/juegos/dex-defense",
    "https://gamercity.io/juegos/dex-defense/",
    # 2026-12-26 06:07 CST 轮人工补封 2 条（精确链接）：
    # Oye, Forever 为无限 oye 娱乐生成页（与同作者 scat.greg
    # 同类），Snow Simulator 为纯视觉落雪模拟玩具，均无工具功能
    "https://oye.greg.technology", "https://oye.greg.technology/",
    "https://claude.ai/artifact/2952JsybtbdwkHsB2iJmsM",
    "https://claude.ai/artifact/2952JsybtbdwkHsB2iJmsM/",
    # 2026-12-26 03:07 CST 轮人工补封 1 条（精确链接）：
    # Swaydio 为摄像头体感节奏纯游戏，非工具，按游戏口径一律拦
    "https://swaydio.com", "https://swaydio.com/",
    # 2026-12-25 22:07 CST 轮人工补封 1 条（精确链接）：
    # GuardingPearSoftware 为 Unity 代码保护/反作弊 SDK 落地页，
    # 无浏览器可直接用的工具功能
    "https://www.guardingpearsoftware.com",
    "https://www.guardingpearsoftware.com/",
    # 2026-12-25 20:37 CST 轮人工补封 3 条（精确链接）：日语脑力
    # 游戏合集与像素游戏 harness 均为纯游戏信号占主导；HighClaws
    # 为智能体沙盒出租服务页，无浏览器可用工具功能信号
    "https://stikastudio.com/myrin/games",
    "https://stikastudio.com/myrin/games/",
    "https://pixelart.studio", "https://pixelart.studio/",
    "https://highclaws.com", "https://highclaws.com/",
    # 2026-12-25 16:07 CST 轮人工补封 1 条（精确链接）：ChatGPT
    # 声音生成功能公告只链通用首页，非直达工具页
    "https://chatgpt.com/?ref=producthunt",
    "https://chatgpt.com",
    # 2026-12-25 16:07 CST 轮人工补封 1 条（精确链接）：Sector
    # Drift 为浏览器 P2P MMO 纯游戏，非工具；github.io 不整域封
    "https://comalice.github.io/sector-drift",
    "https://comalice.github.io/sector-drift/",
    # 2026-12-25 15:07 CST 轮人工补封 1 条（精确链接）：无限 scat
    # 歌唱生成娱乐页，无浏览器可用工具功能信号
    "https://scat.greg.technology", "https://scat.greg.technology/",
    # 2026-12-25 13:07 CST 轮人工补封 1 条（精确链接）：个人站
    # 体验型聆听俱乐部页，无浏览器可用工具功能信号
    "https://me.rawshn.com", "https://me.rawshn.com/",
    # 2026-12-25 09:37 CST 轮人工补封 2 条（精确链接）：AI 智能体
    # 湖心世界模拟观看页、音乐混音街机纯游戏，均无浏览器可用工具
    # 功能信号（游戏/游玩/关卡/分数信号占主导）
    "https://eim1verse.com", "https://eim1verse.com/",
    "https://faderportarcade.com", "https://faderportarcade.com/",
    # 2026-12-25 08:37 CST 轮人工补封 3 条（精确链接）：太空人口
    # 信息展示页、胡佛大坝导览/历史展示站、智能体小岛模拟观看页，
    # 均无浏览器可用工具功能信号
    "https://populationofspace.com", "https://populationofspace.com/",
    "https://hooverdamusa.com", "https://hooverdamusa.com/",
    "https://isleofagents.com", "https://isleofagents.com/",
    # 2026-12-25 07:37 CST 轮人工补封 1 条（精确链接）：SaaS
    # 排名/目录内容页（无浏览器可用工具功能）
    "https://hissingkitty.com/rankings",
    "https://hissingkitty.com/rankings/",
    # 2026-12-25 05:07 CST 轮人工补封 2 条（精确链接）：圣诞打精灵
    # 纯游戏、AI 模型圣诞日历展示页（无工具功能信号）
    "https://santa-vs-everybody.vercel.app",
    "https://santa-vs-everybody.vercel.app/",
    "https://joonaspihlajamaa.com/share/joulukalenteri",
    "https://joonaspihlajamaa.com/share/joulukalenteri/",
    # 2026-12-25 03:37 CST 轮人工补封 1 条（精确链接）：纯 API
    # 平台（标题明示 API for Agents，无浏览器可用工具），且为
    # 归档中唯一缺中文翻译条目，封后翻译缺口清零
    "https://franzpay.franzai.com", "https://franzpay.franzai.com/",
    # 2026-12-25 03:07 CST 轮人工补封 3 条（精确链接）：填字竞速
    # 纯游戏、电台收听娱乐、AI 智能体网络平台落地页
    "https://kestrel.gg", "https://kestrel.gg/",
    "https://crickets.256.fi/guerrilla-radio",
    "https://crickets.256.fi/guerrilla-radio/",
    "https://app.itocita.com", "https://app.itocita.com/",
    # 2026-12-25 01:07 CST 轮人工补封 3 条（精确链接）：陌生人
    # 聊天、圣诞基准娱乐、扑克游戏
    "https://8billionstrangers.pages.dev", "https://8billionstrangers.pages.dev/",
    "https://www.santabench.lol", "https://www.santabench.lol/",
    "https://poker.sanskarshukla.com", "https://poker.sanskarshukla.com/",
    # 2026-12-24 23:07 CST 轮人工补封 3 条（精确链接）：桌游、
    # 多人涂色、match3 游戏
    "https://boardgames.run", "https://boardgames.run/",
    "https://playpainttheplanet.com", "https://playpainttheplanet.com/",
    "https://giftwrappedgames.com/?demo", "https://giftwrappedgames.com/",
    # 2026-12-24 21:07 CST 轮人工补封 4 条（精确链接）：多人钢琴、
    # 飞行游戏、动作游戏、MCP 记忆层落地页
    "https://sharedkeys.netlify.app", "https://sharedkeys.netlify.app/",
    "https://airlinesfun.com", "https://airlinesfun.com/",
    "https://playgama.com/sandbox/game/cn6wjh63irfry5",
    "https://opennoe.com", "https://opennoe.com/",
    # 2026-12-24 19:37 CST 轮人工补封 1 条（精确链接）：柏林墙
    # 3D 展览页
    "https://mackgrenfell.com/berlin-wall", "https://mackgrenfell.com/berlin-wall/",
    # 2026-12-24 16:37 CST 轮积压放行人工补封 2 条（精确链接）：
    # Unse Hanjang 为新年运势算命页，HIFER Holland 为职业
    # 兴趣测评问卷，只拦这两条链接，不封整个域名
    "https://guidepick.kr/?s=pt",
    "https://fermatmind.hifer.ai/en/tests/holland-career-interest-test",
    "https://fermatmind.hifer.ai/en/tests/holland-career-interest-test/",
    # 2026-12-24 16:37 CST 轮人工补封 1 条（精确链接）：
    # agent-progress-guard-study 为研究文章页，非工具，
    # 只拦这一条链接，不封 brickerp.github.io 整个域名
    "https://brickerp.github.io/agent-progress-guard-study",
    "https://brickerp.github.io/agent-progress-guard-study/",
    # 2026-12-24 16:07 CST 轮人工补封 1 条（精确链接）：
    # PlainReq 为 VS Code 等编辑器扩展客户端，非网页工具，
    # 只拦这一条链接，不封 claspware.com 整个域名
    "https://claspware.com/plainreq?ref=producthunt",
    "https://claspware.com/plainreq",
    # 2026-12-24 07:07 CST 轮人工补封 2 条（精确链接）：浏览器策略
    # 游戏、圣诞互动贺卡
    "https://halflight.zindex.co.uk/?from=hn", "https://halflight.zindex.co.uk/",
    "https://wv.band/xmas/?c=hn", "https://wv.band/xmas/",
    # 2026-12-24 05:37 CST 轮人工补封 2 条（精确链接）：DianSou
    # 英文变体（已报过）、巴塞罗那骑行模拟
    "https://diansou.org/en", "https://diansou.org/en/",
    "https://simbarna.com", "https://simbarna.com/",
    # 2026-12-24 02:37 CST 轮新到 5 条人工审补封 2 条（精确链接）：
    # Kiri Tea Pavilion 为步行模拟纯游戏体验（canvas、无工具
    # 界面），Wasmtm /tm/about 为无输入/按钮交互的介绍页，
    # 均非浏览器即开即用工具，只拦这两条链接，不封整个域名
    "https://kiri-pavilion.beyondcompute.net",
    "https://kiri-pavilion.beyondcompute.net/",
    "https://arsh.zip/tm/about",
    "https://arsh.zip/tm/about/",
    # 2026-12-24 01:37 CST 轮人工补封 3 条（精确链接）：滑雪模拟
    # 游戏、用户样式页、只读记录站
    "https://games.appbrain.com/game/ski",
    "https://userstyles.world/style/32238/minimal-hacker-news-dark-mode",
    "https://singularityrecord.com", "https://singularityrecord.com/",
    # 2026-12-24 00:37 CST 轮新到 8 条人工审补封 3 条（精确链接）：
    # Dejapew 为射击计分纯游戏，Ruvix 为 Tangled 仓库页上的
    # 终端编辑器，DocuQueue /slack 为须 Add to Slack 安装到
    # 工作区才能用的 Slack 应用落地页，均非浏览器即开即用
    # 工具，只拦这三条链接，不封整个域名
    "https://allexsen.dev/dejapew",
    "https://allexsen.dev/dejapew/",
    "https://tangled.org/codewithzaqar.tngl.sh/ruvix",
    "https://tangled.org/codewithzaqar.tngl.sh/ruvix/",
    "https://docuqueue.com/slack",
    "https://docuqueue.com/slack/",
    # 2026-12-24 00:07 CST 轮新到 7 条人工审补封 1 条（精确链接）：
    # Dosirun 为地铁追逐纯游戏，只拦这一条链接，不封整个
    # select1.app；标题门同步加 chase game 规则（离线验
    # 全库 9114 条仅命中本条）
    "https://dosirun.select1.app/nyc",
    "https://dosirun.select1.app/nyc/",
    # 2026-12-23 23:07 CST 轮新到 4 条人工审补封 1 条（精确链接）：
    # 27 LEFT 为 747 着陆纯游戏，只拦这一条链接，不封整个个人域名；
    # 标题门同步加 landing game 规则（离线验全库 9109 条仅命中本条）
    "https://wudwerd.github.io/27-left/touchdown",
    "https://wudwerd.github.io/27-left/touchdown/",
    # 2026-12-23 22:07 CST 轮新到 11 条人工审补封 2 条（精确链接）：
    # dopje-dashboard 为 Codeberg 仓库页、Santa Clause in Trouble
    # 为纯游戏，只拦这两条链接，不封整个域名
    "https://codeberg.org/ilpv/dopje-dashboard",
    "https://codeberg.org/ilpv/dopje-dashboard/",
    "https://diyanbogdanov.com/santa",
    "https://diyanbogdanov.com/santa/",
    # 2026-12-23 21:07 CST 轮新到 2 条人工审补封 1 条（精确链接）：
    # Cubicles 为作者自述的网页小游戏（纯游戏，非即开即用工具），
    # 只拦这一条链接，不封整个个人域名
    "https://karimmaassen.com/cubicles",
    "https://karimmaassen.com/cubicles/",
    # 2026-12-23 19:37 CST 轮人工补封 3 条（精确链接）：交易机器人
    # 服务、本地商家数据 API、落地页
    "https://tooribot.netlify.app", "https://tooribot.netlify.app/",
    "https://placefeed.io", "https://placefeed.io/",
    "https://www.rowsurf.com", "https://www.rowsurf.com/",
    # 2026-12-23 16:37 CST 轮积压释放人工审补封 1 条
    # （精确链接）：WriterAPP 为 DOCX 编辑器的信息介绍页
    # （下载/安装信号、无编辑器界面），非即开即用工具页
    "https://roversia.it/writerapp-info-en.html",
    # 2026-12-23 15:37 CST 轮新到 28 条人工审补封 1 条
    # （精确链接）：The_vission 为 AI 新闻聚合站，非工具
    "https://jayaragul.github.io/THE_VISSION",
    "https://jayaragul.github.io/THE_VISSION/",
    # 2026-12-23 13:37 CST 轮人工补封 1 条（精确链接）：活动平台服务
    "https://meetify.sh", "https://meetify.sh/",
    # 2026-12-23 11:07 CST 轮新到 2 条人工审补封 1 条（精确链接）：
    # AI Chicken 为带每日挑战、评分与评判的纯游戏，非浏览器
    # 即开即用工具
    "https://chicken.fluphies.dev", "https://chicken.fluphies.dev/",
    # 2026-12-23 10:07 CST 轮新到 2 条人工审补封 1 条（精确链接）：
    # Galactic Frontier 为多人太空沙盒纯游戏，非浏览器即开即用工具
    "https://galacticfrontier.pages.dev",
    "https://galacticfrontier.pages.dev/",
    # 2026-12-23 09:07 CST 轮新到 3 条人工审补封 2 条（精确链接）：
    # codeosx.dev 为面向旧 Mac OS X 的桌面编程代理（需在本地电脑
    # 运行，非浏览器工具）；arena.salihy.com 为经 MCP 让 AI 代理
    # 对弈的游戏竞技场（纯游戏/评测，非即开即用工具）
    "https://codeosx.dev", "https://codeosx.dev/",
    "https://arena.salihy.com", "https://arena.salihy.com/",
    # 2026-12-23 07:37 CST 轮人工补封 1 条（精确链接）：赛事观看
    # 信息只读查询
    "https://gamedayscope.com", "https://gamedayscope.com/",
    # 2026-12-23 06:07 CST 轮新到 3 条人工审补封 2 条（精确链接）：
    # Summer Challenge 为 1992 年夏季运动游戏复刻纯游戏；Truediff
    # 为需安装接入 AI agent 的依赖 diff 工具（页面以安装信号为主，
    # 无浏览器即开即用界面），均非浏览器即开即用工具
    "https://summer.janjongboom.com", "https://summer.janjongboom.com/",
    "https://truediff.onetothousand.com", "https://truediff.onetothousand.com/",
    # 2026-12-23 03:37 CST 轮新到 2 条人工审补封 1 条（精确链接）：
    # Amazon 电子书商品页为购物/书籍页，非浏览器即开即用工具
    "https://www.amazon.com/Windsurfer-Walt-Lincoln-ebook/dp/B0HTS6H8JT",
    "https://www.amazon.com/Windsurfer-Walt-Lincoln-ebook/dp/B0HTS6H8JT/",
    # 2026-12-23 00:37 CST 轮新到 6 条人工审补封 2 条（精确链接）：
    # Mind Maze 为 Encarta '95 迷宫纯游戏移植、Chess with Me
    # 欢迎页为国际象棋对弈/学习游戏（无分析工具输入界面），
    # 均非浏览器即开即用工具
    "https://encarta95.online/mindmaze", "https://encarta95.online/mindmaze/",
    "https://chess-with-me.com/welcome", "https://chess-with-me.com/welcome/",
    # 2026-12-22 23:37 CST 轮新到 6 条人工审补封 4 条（精确链接）：
    # Seiko 7009 为机械表交互模拟展示、SlideshowReader 为扩展型
    # 阅读产品落地页（无网页输入界面）、Deltify 为需注册接入的
    # 文档生成 SaaS 平台、MomentLanes 该链接为 HN 预测数据
    # 时间线示例页，均非浏览器即开即用工具
    "https://arkham.github.io/seiko-7009",
    "https://arkham.github.io/seiko-7009/",
    "https://slideshowreader.com", "https://slideshowreader.com/",
    "https://deltify.net", "https://deltify.net/",
    "https://momentlanes.app/?example=hn-predictions-history",
    # 2026-12-22 22:37 CST 轮人工补封 5 条（精确链接）：虚拟骑行、
    # 冥想场景、只读仪表盘、新闻站、餐厅目录
    "https://bike-around-mumbai.netlify.app", "https://bike-around-mumbai.netlify.app/",
    "https://aquiettemple.org/?site=banff-lake&room=med&mins=2",
    "https://chrisbeach.co.uk/printer-dashboard", "https://chrisbeach.co.uk/printer-dashboard/",
    "https://fpc.news", "https://fpc.news/",
    "https://logeateries.com", "https://logeateries.com/",
    # 2026-12-22 20:07 CST 轮新到人工审补封 1 条（精确链接）：
    # PulseDiff 首页为定价/登录型落地页、无浏览器内可直接用的
    # 交互工具，非即开即用工具
    "https://pulsediff.com", "https://pulsediff.com/",
    # 2026-12-22 19:07 CST 轮新到人工审补封 2 条（精确链接）：
    # VibeEval 为需注册/付费并接入代理的安全监控 SaaS 服务、
    # Smartest Chess Country 为按国家排名的纯国际象棋游戏，
    # 均非浏览器即开即用工具
    "https://vibe-eval.com", "https://vibe-eval.com/",
    "https://smartestchesscountry.vercel.app",
    "https://smartestchesscountry.vercel.app/",
    # 2026-12-22 16:37 CST 轮新到人工审补封 2 条（精确链接）：
    # Flowhow 为企业知识上下文层 SaaS（候补名单型落地页）、
    # Prohostings 为 Airbnb AI 联合房东 SaaS 服务（注册/付费型），
    # 均非浏览器即开即用工具
    "https://flowhow.com/?ref=producthunt", "https://flowhow.com?ref=producthunt",
    "https://prohostings.com/?ref=producthunt", "https://prohostings.com?ref=producthunt",
    # 2026-12-22 16:07 CST 轮待验释放人工审补封 3 条（精确链接）：
    # Straphanger 为每日地铁纯游戏、Keyvalstore 为纯 HTTP API
    # 键值存储服务、Bopbop 为解压浏览器玩具集合，均非工具
    "https://playstraphanger.com/?ref=producthunt", "https://playstraphanger.com?ref=producthunt",
    "https://keyvalstore.com", "https://keyvalstore.com/",
    "https://www.bopbop.toys", "https://www.bopbop.toys/",
    # 2026-12-22 16:07 CST 轮新到人工审补封 3 条（精确链接）：
    # Recupra 为诊所空档填补 SaaS 服务、Ample Computer 为编码
    # 代理云服务器/数据库基础设施服务、String 为 AI 代理交易
    # 市场，均非浏览器即开即用工具
    "https://recupra.com/?ref=producthunt", "https://recupra.com?ref=producthunt",
    "https://ample.computer/?ref=producthunt", "https://ample.computer?ref=producthunt",
    "https://string.tech/?ref=producthunt", "https://string.tech?ref=producthunt",
    # 2026-12-22 11:37 CST 轮人工补封 1 条（精确链接）：模型代币
    # 汇率只读看板
    "https://tokenrate.shiptiffin.app", "https://tokenrate.shiptiffin.app/",
    # 2026-12-22 09:07 CST 轮新到人工审补封 1 条（精确链接）：
    # Pokemon Gameplay Simulator 为纯游戏模拟，非工具；
    # 只拦这一条链接，不封整个域名
    "https://eskibars.github.io/visualizations/retro/pokemon.html",
    # 2026-12-22 07:44 CST 轮新到人工审补封 2 条（精确链接）：
    # Anticapitalism Christmas 为 0 元神秘礼物交换体验、非工具；
    # STVN 为强类型值表示法规范/文档站，无浏览器可用工具
    "https://anticapitalism.christmas/en", "https://anticapitalism.christmas/en/",
    "https://stvnadore.org", "https://stvnadore.org/",
    # 2026-12-22 01:37 CST 轮人工补封 8 条（精确链接）：SaaS 落地页、
    # 票务服务、交易机器人服务、目录站、戒酒应用、纸箱公司、
    # 闹钟应用、产品发布目录
    "https://olyvanta.com/?ref=smollaunch", "https://olyvanta.com/?ref=smollaunch/",
    "https://reelcognito.com?ref=smollaunch", "https://reelcognito.com/?ref=smollaunch",
    "https://drivbots.com?ref=smollaunch", "https://drivbots.com/?ref=smollaunch",
    "https://happyhourhawk.com?ref=smollaunch", "https://happyhourhawk.com/?ref=smollaunch",
    "https://oriznsober.com?ref=smollaunch", "https://oriznsober.com/?ref=smollaunch",
    "https://intepacs.com?ref=smollaunch", "https://intepacs.com/?ref=smollaunch",
    "https://dopaminesafari.com?ref=smollaunch", "https://dopaminesafari.com/?ref=smollaunch",
    "https://launchroulette.io?ref=smollaunch", "https://launchroulette.io/?ref=smollaunch",
    # 2026-12-22 00:37 CST 轮新到人工审补封 4 条（精确链接）：
    # First Day on the Internet 为识别诈骗/AI 假货的测验式体验、
    # Virtual Walk the Stanford Campus 为虚拟漫步体验、Native
    # C++ Games 为纯游戏集合、ApexHierarchy 为付费高管时间线
    # 索引/数据库服务，均非浏览器即开即用工具
    "https://firstdayontheinternet.com",
    "https://firstdayontheinternet.com/",
    "https://walkstanford.com", "https://walkstanford.com/",
    "https://sx.meltingpotgames.com",
    "https://sx.meltingpotgames.com/",
    "https://apexhierarchy.com", "https://apexhierarchy.com/",
    # 2026-12-21 23:37 CST 轮新到人工审补封 4 条（精确链接）：
    # Olivares AI 为自托管 Linux 服务器软件（实测 download/install
    # 信号）、奥地利 3D 驾驶为纯游戏体验、Winter Post 为多人派对
    # 纯游戏、Color Mixing 为配色纯游戏，均非工具
    "https://olivares.ai", "https://olivares.ai/",
    "https://run.httpd.app/bin/gtv7", "https://run.httpd.app/bin/gtv7/",
    "https://playwinterpost.com", "https://playwinterpost.com/",
    "https://playcolormixing.com/play", "https://playcolormixing.com/play/",
    # 2026-12-21 22:37 CST 轮人工补封 7 条（精确链接）：纯游戏 3 条
    # （Glyphfall、Daily Pop、Alibi）、圣诞小屋新奇页、自托管构建
    # 缓存 FosterStack、基准索引 Harness Index、RSS 索引搜索
    "https://glyphfallthegame.com", "https://glyphfallthegame.com/",
    "https://playdailypop.com", "https://playdailypop.com/",
    "https://alibidesk.com/en/daily-case", "https://alibidesk.com/en/daily-case/",
    "https://xmas.maxcgames.org", "https://xmas.maxcgames.org/",
    "https://fosterstack.com", "https://fosterstack.com/",
    "https://harnessindex.dev", "https://harnessindex.dev/",
    "https://feedrule.github.io/indexer", "https://feedrule.github.io/indexer/",
    # 2026-12-22 04:07 CST 轮新到人工审补封 3 条（精确链接）：
    # Deducle 为每日推理问答纯游戏、Panopticon 为全球直播
    # 摄像头聚合观看站、Aloud Library 为朗读内容库，均非工具
    "https://deducle.com",
    "https://deducle.com/",
    "https://panopticon-sand.vercel.app",
    "https://panopticon-sand.vercel.app/",
    "https://www.aloudlibrary.com",
    "https://www.aloudlibrary.com/",
    # 2026-12-21 20:37 CST 轮新到人工审补封 3 条（精确链接）：
    # Camisapedia 为足球球衣百科内容站、Smartest Country 与
    # Krillion Compass 均为纯 trivia 游戏，均非工具
    "https://www.camisapedia.com",
    "https://www.camisapedia.com/",
    "https://smartest-country.org",
    "https://smartest-country.org/",
    "https://krillionunlimited.co/compass",
    "https://krillionunlimited.co/compass/",
    # 2026-12-21 19:37 CST 轮新到人工审补封 1 条（精确链接）：
    # civ.one 为浏览器版 Civilization 克隆纯游戏，非工具
    "https://civ.one",
    "https://civ.one/",
    # 2026-12-21 15:37 CST 轮二轮生成新到人工审补封 1 条
    # （精确链接）：TechFlex Toolkit 为 Windows IT 工具包
    # 下载页，需下载安装，只拦这一条链接，不封 github.io
    "https://dor2500.github.io/TechFlex-Toolkit",
    "https://dor2500.github.io/TechFlex-Toolkit/",
    # 2026-12-21 11:37 CST 轮人工补封 1 条（精确链接）：
    # AI Risk Repository 为 AI 网络风险到控制框架的映射资料库，
    # 属参考/索引页，无浏览器内可直接用的工具
    "https://airiskrepo.com",
    "https://airiskrepo.com/",
    # 2026-12-21 09:07 CST 轮新到人工审补封 1 条（精确链接）：
    # Lead Rescue 为询盘处理 SaaS 的定价/试用落地页，页面上
    # 无可直接使用的工具，只拦这一条链接，不封 pages.dev
    "https://xargaar-tools.pages.dev/lead-rescue",
    "https://xargaar-tools.pages.dev/lead-rescue/",
    # 2026-12-21 08:37 CST 轮新到人工审补封 3 条（精确链接）：
    # Astra's virtual pet 为虚拟宠物娱乐体验、108-Lecture ML
    # Book 为机器学习教材内容页、cylindrical x hexmap sliding
    # puzzle 为纯滑块拼图游戏，均非浏览器即开即用工具，
    # 只拦这三条链接，不封 github.io 等整个域名
    "https://westoncb.github.io/pip_virtual_pet",
    "https://westoncb.github.io/pip_virtual_pet/",
    "https://kestreldevtools.site/ml108.html",
    "https://kestreldevtools.site/ml108.html/",
    "https://pj-corridor.net/side-six/side-six.html?type=normal",
    "https://pj-corridor.net/side-six/side-six.html",
    # 2026-12-21 06:37 CST 轮新到人工审补封 2 条（精确链接）：
    # Billet 为 macOS/Windows/Linux 三平台桌面应用下载页；
    # Barry 为条码解码库静态落地页，无浏览器内交互演示，
    # 均非浏览器即开即用工具，只拦这两条链接
    "https://mktwsk.com/billet",
    "https://mktwsk.com/billet/",
    "https://s1artie.github.io/barry",
    "https://s1artie.github.io/barry/",
    # 2026-12-21 05:07 CST 轮新到人工审补封 3 条（精确链接）：
    # SF Rush 2049 为多人在线纯游戏、Tendling 为 AI 聊天电子宠物、
    # Two browser games 为两款儿童浏览器纯游戏，均无工具属性，
    # 只拦这三条链接，不封 gross.is / claude.ai 整个域名
    "https://rush.gross.is",
    "https://rush.gross.is/",
    "https://tendling.pet",
    "https://tendling.pet/",
    "https://claude.ai/artifact/DHLucgDb1KKTTTkHSwoYLi",
    "https://claude.ai/artifact/DHLucgDb1KKTTTkHSwoYLi/",
    # 2026-12-21 04:07 CST 轮新到人工审补封 1 条（精确链接）：
    # Aleph 页面无浏览器内编辑信号、带下载路径，为大纲应用
    # 下载落地页，非浏览器即开即用工具，只拦这一条链接，
    # 不封 github.io
    "https://macedotavares.github.io/aleph",
    "https://macedotavares.github.io/aleph/",
    # 2026-12-21 00:07 CST 轮新到人工审补封 1 条（精确链接）：
    # Playing Mozart with Claude 为音乐实验随笔加音频试听，
    # 非浏览器即开即用工具，只拦这一条链接，不封 github.io
    "https://kennygrant.github.io/mozart/index.html",
    "https://kennygrant.github.io/mozart/index.html/",
    # 2026-12-20 23:37 CST 轮新到人工审补封 1 条（精确链接）：
    # Diffective 为找 bug 的纯调试游戏，非浏览器即开即用工具，
    # 只拦这一条链接，不封 softdev23.com 整个域名
    "https://softdev23.com/diffective",
    "https://softdev23.com/diffective/",
    # 2026-12-20 22:37 CST 轮新到人工审补封 4 条（精确链接）：
    # Kinetic 为公司资料模板演示页、Colleaf 为桌面版下载的办公
    # 套件、Baran 为本地 CLI 工具目录、Timber Peel 3D 为纯
    # 解谜游戏，均非浏览器即开即用工具，只拦这四条链接
    "https://kinetic-profile-web-kohl.vercel.app",
    "https://kinetic-profile-web-kohl.vercel.app/",
    "https://colleaf.com",
    "https://colleaf.com/",
    "https://aoodiakdiro0001-ops.github.io/baran-cli-tools",
    "https://aoodiakdiro0001-ops.github.io/baran-cli-tools/",
    "https://kiteotter.com/games/timber-peel-3d",
    "https://kiteotter.com/games/timber-peel-3d/",
    # 同轮 Cinaeva 经浏览器实测为互动影视与游戏内容平台，
    # 非实用工具，只拦这一条链接
    "https://cinaeva.xyz",
    "https://cinaeva.xyz/",
    # 2026-12-20 16:07 CST 轮三轮生成积压释放人工审补封 2 条
    # （精确链接）：PlaySync 规划器为付费下载、Perler 图案页为
    # 可打印图案目录，均非浏览器即开即用工具，只拦这两条链接
    "https://playsync.club/products/playsync-court-night-planner",
    "https://perlerbeads.pics/patterns",
    # 2026-12-20 16:07 CST 轮新到人工审补封 2 条（精确链接）：
    # 物理小人抛掷与 Torus Puzzle 均为纯游戏/玩具，无工具属性，
    # 只拦这两条链接
    "https://mapuchu.com",
    "https://pj-corridor.net/side-six/torus.html?type=Colors",
    "https://pj-corridor.net/side-six/torus.html",
    # 2026-12-20 15:37 CST 轮新到人工审补封 2 条（精确链接）：
    # Money Starter Workbook 为需下载的 Excel 工作簿、XI League
    # 为梦幻足球纯游戏，均非浏览器工具，只拦这两条链接
    "https://money-01a28d.campzilo.com/money-starter-workbook.html",
    "https://xileague.com/football/premier-league-fantasy",
    "https://xileague.com/football/premier-league-fantasy/",
    # 同轮二轮生成新到人工审补封 1 条（精确链接）：DevPossible
    # 产品页为需下载安装的软件目录，只拦这一条链接
    "https://devpossible.com/products",
    "https://devpossible.com/products/",
    # 2026-12-20 12:07 CST 轮新到人工审补封 1 条（精确链接）：
    # DeckLab 为 roguelike 卡牌对战纯游戏（脚本信号以对战、敌人、
    # 回合为主，无编辑或模拟工具功能），只拦这一条链接
    "https://decklab-2vs2.onrender.com",
    "https://decklab-2vs2.onrender.com/",
    # 2026-12-20 06:37 CST 轮新到人工审补封 1 条（精确链接）：
    # Infinite Christmas Tree Zoom 为圣诞树无限缩放的纯娱乐
    # 观赏页，无创建、编辑或导出等工具功能，只拦这一条链接
    "https://antoinemopa.github.io/tree-2026/?m=eyJ0IjoiTWVycnkgQ2hyaXN0bWFzIEhOISIsImIiOiIifQ",
    "https://antoinemopa.github.io/tree-2026",
    # 2026-12-20 05:07 CST 轮新到人工审补封 2 条（精确链接）：
    # The Leak Archive 为泄漏邮件/音频/视频的内容档案站、PRPL
    # 首页为编程语言文档站（工具链须安装，在线 IDE 在 /ide/
    # 子路径，信源直链 IDE 时仍可收），均非点开直接用的工具，
    # 只拦这两条链接
    "https://theleakarchive.vercel.app",
    "https://theleakarchive.vercel.app/",
    "https://prpl.sndv.xyz",
    "https://prpl.sndv.xyz/",
    "https://prpl.sndv.xyz/index.html",
    # 2026-12-20 03:07 CST 轮新到人工审补封 2 条（精确链接）：
    # Guess What AI's Think 为派对纯游戏、Bigboard.games 为把
    # 手机拼成游戏棋盘的纯游戏，均非浏览器工具，只拦这两条链接
    "https://superdupersays.com",
    "https://superdupersays.com/",
    "https://bigboard.games",
    "https://bigboard.games/",
    # 2026-12-20 02:07 CST 轮新到人工审补封 3 条（精确链接）：
    # 10Tracks 为按国家听热门歌曲的探索页、AI Chess Championship
    # 为 LLM 象棋锦标赛观赛页、Small Mistakes 为答题纯游戏，
    # 均非浏览器里直接用的工具，只拦这三条链接
    "https://10tracks.pages.dev",
    "https://10tracks.pages.dev/",
    "https://aichesschampionship.com",
    "https://aichesschampionship.com/",
    "https://smallmistakes.app",
    "https://smallmistakes.app/",
    # 2026-12-20 01:07 CST 轮新到人工审补封 2 条（精确链接）：
    # The Back Page 为每日谜题纯游戏、Fresh Remote Roles 为远程
    # 职位聚合目录，均非浏览器里直接用的工具，只拦这两条链接
    "https://thebackpage.vercel.app",
    "https://thebackpage.vercel.app/",
    "https://freshremoteroles.com",
    "https://freshremoteroles.com/",
    # 2026-12-19 21:37 CST 轮新到人工审补封 1 条（精确链接）：
    # Demoepos 为读者投票推进的互动故事阅读体验，非浏览器工具
    "https://www.demoepos.online/welcome",
    "https://www.demoepos.online/welcome/",
    # 2026-12-19 19:37 CST 轮新到人工审补封 2 条（精确链接）：
    # Plus UI Design 首页为 Figma 插件与扩展集合（域名下有真
    # 网页工具子页，不封整域）、Sprig Desk 为可下载的报价
    # CSV 模板与打印清单，非浏览器即开即用工具
    "https://www.plusuidesign.com",
    "https://sprigdesk.deed.page",
    # 2026-12-19 manual repair: directory / SaaS / dashboard / people-search / pure game
    "https://annuairevoyance.org/radar",
    "https://sopererp.com",
    "https://getfaultline.live",
    "https://www.findoldneighbors.com",
    "https://usdot411.com",
    "https://dimsumshuffle.com/en",
    # 2026-12-19 manual repair: pure car game / social platform, not tools
    "https://nergal.se",
    "https://breach.blue",
    # 2026-12-19 14:07 CST 轮新到人工审补封 3 条（精确链接）：
    # Repoweight Context Diff 为静态示例报告页（仅过滤框）、chaOS 为
    # git 仓库页的裸机 LLM 引擎、Nightdrive 为纯驾驶游戏/体验；
    # 均非浏览器里直接用的工具，只拦这三条链接
    "https://metraflaxtech-png.github.io/repoweight/examples/context-diff.html",
    "https://git.exil.es/chaos/chaOS-sn-mc-blackwell",
    "https://git.exil.es/chaos/chaOS-sn-mc-blackwell/",
    "https://nightdrive.segfaulte.com",
    "https://nightdrive.segfaulte.com/",
    # 2026-12-18 manual repair: Elsewhere online city = social community, not a tool (both domains)
    "https://elsewhere.builders",
    "https://elsewhere.atsushi1551.workers.dev",
    # 2026-12-19 07:37 CST 轮新到人工审补封 1 条（精确链接）：
    # Distribution Factory 为给 Claude Code/Codex 编程代理用的
    # 开源营销产品页，工具不在浏览器里直接用；只拦这一条链接
    "https://telosplatforms.com/products/distribution-factory",
    "https://telosplatforms.com/products/distribution-factory/",
    # 2026-12-19 00:07 CST 轮新到人工审补封 1 条（精确链接）：
    # UTF-8 Crash Course 为五节互动课程/讲解页，非工具本身；
    # 只拦这一条链接，不封 github.io 整域
    "https://atheljcarlton.github.io/learn-unicode-site",
    "https://atheljcarlton.github.io/learn-unicode-site/",
    # 2026-12-18 23:07 CST 轮新到人工审补封 4 条（精确链接）：
    # Sýndarvík 为 GTA 风格开放世界纯游戏、Coffee Cup Navigation
    # 为互动说明文、Usable Prices 为艺术价格清单、Petronas Twin
    # Towers 为 3D 漫游展示页，均非浏览器即开即用工具；
    # 只拦这 4 条链接，不封各自整域
    "https://syndarvik.is/index.html?lang=en",
    "https://syndarvik.is/index.html",
    "https://suvakov.github.io/vibes/CoffeeCupNavigation/index.html",
    "https://teika-yen.github.io",
    "https://petronas-towers-atlas-451.redpencil.chatgpt.site",
    # 2026-12-18 manual repair review: VS Code ext / directory search / MUD game / explainer / template catalog / content index
    "https://glitnir.gimlelabs.com/ide",
    "https://whentools.com/search",
    "https://zelvet.com/World",
    "https://obsolescence.dev/arpanet_home.html",
    "https://dielinemaker.com/dielines",
    "https://enshittification.peng.ly",
    # 2026-12-18 17:37 CST 轮新到人工审补封 2 条（精确链接）：
    # AI Tank Arena 为在线坦克纯游戏、Ashes and Odds 为
    # 卡牌构建 roguelike 纯游戏，按游戏口径一律拦；
    # 只拦这两条链接，不封各自整域
    "https://aitankarena.com",
    "https://aitankarena.com/",
    "https://www.aitankarena.com",
    "https://www.aitankarena.com/",
    "https://xkqr.org/ashes-and-odds",
    "https://xkqr.org/ashes-and-odds/",
    # 2026-12-18 06:07 PST 轮新到人工审补封 1 条（精确链接）：
    # StreetSiege 3D 为输入街道在 3D 场景防守的纯游戏，
    # 按游戏口径一律拦；只拦这一条链接，不封 beacon.host 整域
    "https://streetsiege-3d.beacon.host",
    "https://streetsiege-3d.beacon.host/",
    # 2026-12-18 15:37 CST 轮新到人工审补封 2 条（精确链接）：
    # 3Pick2 为每日三选二纯游戏，按游戏口径一律拦；
    # Meta-Information 为提示词主题文章页，非工具；
    # 只拦这两条链接，不封各自整域
    "https://3pick2.com",
    "https://3pick2.com/",
    "https://www.3pick2.com",
    "https://www.3pick2.com/",
    "https://real-egor.wtf/meta-information.html",
    "https://real-egor.wtf/meta-information.html/",
    # 同轮二次生成新到 Engain 为高价 Reddit 营销服务落地页，
    # 首页点开不能直接当工具用，精确链接拦，不封整个域名
    "https://www.engain.io",
    "https://www.engain.io/",
    "https://engain.io",
    "https://engain.io/",
    # 2026-12-18 12:07 CST 轮新到人工审补封 1 条（精确链接）：
    # WE20 Convention Finder 为桌游大会活动目录查找页，
    # 非浏览器即开即用工具本身；只拦这一条链接，不封整个域名
    "https://www.we20.de/events",
    "https://www.we20.de/events/",
    "https://we20.de/events",
    "https://we20.de/events/",
    # 2026-12-18 04:37 CST 轮新到人工审补封 1 条（精确链接）：
    # Budget Bonfire 为品牌付费上榜的 B2B 营销排行榜，
    # 点开不能直接当工具用，非浏览器可直接用的工具；
    # 只拦这一条链接，不封整个域名
    "https://www.budgetbonfire.com",
    "https://www.budgetbonfire.com/",
    "https://budgetbonfire.com",
    "https://budgetbonfire.com/",
    # 同轮二次生成新到 SunHost Resorts 为度假公寓租赁站，
    # 非浏览器可直接用的工具，精确链接拦，不封整个域名
    "https://sunhostresorts.com",
    "https://sunhostresorts.com/",
    "https://www.sunhostresorts.com",
    "https://www.sunhostresorts.com/",
    # 2026-12-18 04:07 CST 轮新到人工审补封 1 条（精确链接）：
    # Traffic Doctor 为需注册并连接 Search Console/Bing 账号
    # 才能用的 SEO 仪表盘 SaaS 落地页，首页点开不能直接用，
    # 非浏览器可直接用的工具；只拦这一条链接，不封整个域名
    "https://traffic.doctor",
    "https://traffic.doctor/",
    # 2026-12-18 03:37 CST 轮新到人工审补封 5 条（精确链接）：
    # Aether 为塔罗占卜娱乐站、Calernia 为小说世界地图内容页、
    # Dormouse 为需下载的终端应用（页上下载信号明显）、
    # PressAudit 为政治人格测试问卷、Actowa 为试点期门店
    # 对话监听服务落地页，均非浏览器可直接用的工具；
    # 只拦这几条链接，不封各自整域
    "https://aetherreadings.com",
    "https://aetherreadings.com/",
    "https://calernia.fyi/map",
    "https://calernia.fyi/map/",
    "https://dormouse.sh/tools",
    "https://dormouse.sh/tools/",
    "https://pressaudit.org/free-political-personality-test",
    "https://pressaudit.org/free-political-personality-test/",
    "https://actowa.com",
    "https://actowa.com/",
    # 2026-12-18 02:07 CST 轮新到人工审补封 1 条（精确链接）：
    # Breach 为终端黑客主题纯游戏，按游戏口径一律拦，
    # 只拦这一条链接，不封整个域名
    "https://breachgame.xyz",
    "https://breachgame.xyz/",
    # 同轮二次生成新到 SystemsPal 为承包商建站与 AI 系统
    # 代运营服务落地页，非浏览器可直接用的工具，精确链接拦
    "https://systemspal.com",
    "https://systemspal.com/",
    # 2026-12-18 01:07 CST 轮新到人工审补封 1 条（精确链接）：
    # Wovi 为互动 CS/数据库/AI 课程站，属课程内容非浏览器工具，
    # 只拦这一条链接，不封整个域名
    "https://wovi.world/courses",
    "https://wovi.world/courses/",
    # 2026-12-18 07:07 PST 轮被拦后主聊人工审补封：
    # worldclock 时区 API 页为纯 API，非浏览器工具，精确链接拦
    "https://www.worldclock.com/time-api",
    "https://www.worldclock.com/time-api/",
    # 2026-12-17 21:37 CST 轮新到人工审补封 4 条（精确链接）：
    # 日语家庭短语卡为单张内容卡、MT Sheet Merge 为需安装的
    # Sheets 插件、ExtraWork Ledger 为下载模板型台账、
    # Catalog Drift Check 为无可用功能的试点落地页；离线验
    # 全库各仅命中本条，0 误伤，不封各自整域
    "https://betterthanhtml.com/workshop/atdxmggs",
    "https://betterthanhtml.com/workshop/atdxmggs/",
    "https://mosttechnologies.in/apps/mt-sheet-merge-split",
    "https://mosttechnologies.in/apps/mt-sheet-merge-split/",
    "https://extrawork-ledger.bloomybear1.chatgpt.site",
    "https://extrawork-ledger.bloomybear1.chatgpt.site/",
    "https://catalog-drift-check.silkencity512.chatgpt.site/?src=directory",
    # 2026-12-17 20:37 CST 轮三次生成新到 10 条人工审补封 2 条
    # （精确链接）：同屋 Roomie House 为虚拟室友陪聊娱乐、
    # ImportSidekick 为代找代验中国供应商的服务落地页，均非
    # 浏览器即开即用工具；离线验过全库各仅命中本条，0 误伤，
    # 不封各自整域
    "https://roomie.aishejipai.top",
    "https://roomie.aishejipai.top/",
    "https://importsidekick.com",
    "https://importsidekick.com/",
    # 2026-12-17 20:37 CST 轮二次生成新到 33 条人工审补封 12 条
    # （精确链接）：Sprites 为代做代投广告服务、MyInfluencer 为
    # 网红数据库目录、Nextline 为 Mac/Windows 桌面会议应用、
    # Great Work Labs 为纯 API 模型平台、SERP X-Ray 为索引代提交
    # 服务、Contractorbell 为保险续保线索数据、Minecraft The Sift
    # 与 Best MW4 为游戏数据/攻略追踪、Shanhe Atlas 为游戏引擎
    # 策略地图资产演示、GlobalDev 为新站发布目录、KhuiWai 为
    # LINE 群翻译机器人、AlphaDrama 为只有展示定价的 AI 视频
    # 服务落地页。均非浏览器即开即用工具，离线验过全库各仅命中
    # 本条，0 误伤，不封各自整域
    "https://sprites.ai",
    "https://sprites.ai/",
    "https://myinfluencer.co",
    "https://myinfluencer.co/",
    "https://nextline.bling.new",
    "https://nextline.bling.new/",
    "https://labs.greatwork.company",
    "https://labs.greatwork.company/",
    "https://serpxray.com",
    "https://serpxray.com/",
    "https://contractorbell.com",
    "https://contractorbell.com/",
    "https://thesift.online",
    "https://thesift.online/",
    "https://bestmw4.com/camo-tracker",
    "https://bestmw4.com/camo-tracker/",
    "https://atlas.dynasturn.com/?lang=en",
    "https://globaldev.store",
    "https://globaldev.store/",
    "https://khuiwai.com",
    "https://khuiwai.com/",
    "https://www.getalphadrama.com",
    "https://www.getalphadrama.com/",
    # 2026-12-17 20:37 CST 轮新到 34 条人工审补封 5 条（精确链接）：
    # KrillSprint 为 30 秒答题竞速、Meowdoku Online 为纯游戏加攻略站，
    # 均属纯游戏；MyZia 为代运营式 AI 搜索优化服务落地页、BriefJet
    # 为客户报告服务落地页、Ondarlin 为只有展示与定价的 AI 视频生成
    # 落地页，均无可直接使用的工具界面。离线验过全库各仅命中本条，
    # 0 误伤，不封各自整域
    "https://krillsprint.com",
    "https://krillsprint.com/",
    "https://meowdokuonline.com",
    "https://meowdokuonline.com/",
    "https://myzia.io",
    "https://myzia.io/",
    "https://briefjet.elvenflint1026.chatgpt.site",
    "https://briefjet.elvenflint1026.chatgpt.site/",
    "https://ondarlin.com",
    "https://ondarlin.com/",
    # 2026-12-17 20:07 CST 轮新到 5 条人工审补封 1 条（精确链接）：
    # AI SEO Robot 为需注册开通的 AI 博客代写 SaaS 服务落地页，
    # 页面只有营销与开通入口、无可直接使用的工具界面；离线验过
    # 全库仅命中本条，0 误伤，不封整域
    "https://aiseorobot.com",
    "https://aiseorobot.com/",
    # 同轮二次生成新到 1 条人工审补封：valecagir 为伊斯坦布尔
    # 摩托快递服务商站，无可直接使用的工具界面；只拦这一条链接
    "https://www.valecagir.com",
    "https://www.valecagir.com/",
    # 2026-12-17 17:37 CST 轮新到 5 条人工审补封 2 条（精确链接）：
    # Post-Quantum Blockchains 为区块链抗量子能力信息追踪页
    # （数据榜单，非可操作工具）；PocketContext 链到的是服务
    # 演示页（截图/视频导览，到不了工具本体）。均不封整域，
    # 离线验过全库各仅命中本条，0 误伤
    "https://balance0014.github.io/post-quantum-blockchains",
    "https://balance0014.github.io/post-quantum-blockchains/",
    "https://www.pocketcontext.com/demo",
    "https://www.pocketcontext.com/demo/",
    # 2026-12-17 13:37 CST 轮新到 2 条人工审补封 1 条（精确链接）：
    # Zipt 条目链到的是其自家一条示例短链的 JS 跳转页，点开即跳往
    # 别站、到不了短链工具本体，根站对探查返回 403；只拦这一条
    # 链接，不封 zipt.io 整域，日后链到工具本体的条目仍可收
    "https://www.zipt.io/psetlt",
    "https://www.zipt.io/psetlt/",
    # 2026-12-17 10:07 CST 轮新到 4 条人工审补封 2 条（精确链接）：
    # Rustty Rabbit 为需部署运行的 AMQP 消息中间件（服务端软件），
    # Astrograph 为 Astroneer 游戏资源/合成图谱（游戏攻略型），
    # 均非浏览器即开即用工具，不封各自整域；Photo Timestamp 链到
    # /zh/faq 常见问题页，由新增 faq 路径段门拦下
    "https://rmq.digitalxero.dev",
    "https://rmq.digitalxero.dev/",
    "https://astrograph.akuk.in",
    "https://astrograph.akuk.in/",
    # 2026-12-17 09:07 CST 轮新到 2 条人工审补封 1 条（精确链接）：
    # goodbuild 为儿童游戏平台，属纯游戏、非浏览器工具；实测
    # 确认，离线验过全库仅命中本条，0 误伤，不封整域
    "https://goodbuild.cc",
    "https://goodbuild.cc/",
    # 2026-12-17 08:07 CST 轮新到 6 条人工审补封 2 条（精确链接）：
    # Drive 为真实地图道路驾驶模拟，属纯游戏；Agent Threads 为
    # 面向智能体的 API/MCP 通信平台，属纯 API 平台。均非浏览器
    # 即开即用工具，不封各自整域
    "https://drive.getbutterfly.com",
    "https://drive.getbutterfly.com/",
    "https://threads.swerdlow.dev",
    "https://threads.swerdlow.dev/",
    # 2026-12-17 07:37 CST 轮新到 6 条人工审补封 4 条（精确链接）：
    # Local LLM Lab 为无交互控件的个人进度追踪页；WGSL 页为布料与
    # 光照图形演示；Trippy 为 iMessage 机器人落地页、无网页工具界面；
    # Pokékid 为儿童内容探索页。均非浏览器即开即用工具，不封各自整域
    "http://104.207.89.106:8110",
    "http://104.207.89.106:8110/",
    "https://mehmetoguzderin.github.io/wgsl-202612-flash-1214/index.html",
    "https://www.trippyapp.xyz",
    "https://www.trippyapp.xyz/",
    "https://trippyapp.xyz",
    "https://trippyapp.xyz/",
    "https://pokekid.eu",
    "https://pokekid.eu/",
    # 2026-12-17 06:37 CST 轮新到 3 条人工审补封 2 条（精确链接）：
    # Hamelin Cats 为纯游戏；随机加载提示页为娱乐内容页。
    # 均非浏览器即开即用工具，不封各自整域
    "https://lab.specr.net/hamelin-cats",
    "https://lab.specr.net/hamelin-cats/",
    "https://tips.eye.rip",
    "https://tips.eye.rip/",
    # 2026-12-17 05:37 CST 轮新到 3 条人工审补封（精确链接）：
    # Who's Hiring Devs 为开发者招聘信息聚合板，是内容/目录型
    # 站点而非浏览器即开即用工具；只拦本条链接，不封整域
    "https://www.whoshiringdevs.com",
    "https://whoshiringdevs.com",
    # 2026-12-17 04:37 CST 轮新到 6 条人工审补封（精确链接）：
    # Jeeves 为带 App Store/下载信号的晨间闹钟应用；
    # MTA Rewind 为地铁年度数据回顾页。均非浏览器即开
    # 即用工具，不封各自整域；两链接离线验过全库各仅
    # 命中本条，0 误伤
    "https://aggressive.se/jeeves",
    "https://aggressive.se/jeeves/",
    "https://data.mta.info/rewind",
    # 2026-12-17 04:07 CST 轮探查 pass 人工审补封（精确链接）：
    # AWS Amplify 为需 AWS 账号的云开发平台服务落地页，无浏览器
    # 即开即用工具界面；只拦本条 PH 链接与解析目标，不封整域
    "https://www.producthunt.com/products/aws",
    "https://aws.amazon.com/amplify/?ref=producthunt",
    "https://aws.amazon.com/amplify",
    # 2026-12-17 03:37 CST 轮新到 8 条人工审补封 2 条（精确链接）：
    # Monologue 为需账号与 API 接入的 AI 智能体动态服务落地页、
    # 无浏览器即开即用界面；餐厅 ERP 克隆页实测为无工具界面的
    # 纯文本空壳。均非即开即用工具，不封各自整域；两链接离线
    # 验过全库各仅命中本条，0 误伤
    "https://www.monologue.events",
    "https://monologue.events",
    "https://restaurant.typeser.com",
    # 2026-12-17 02:37 CST 轮新到 4 条人工审补封 2 条（精确链接）：
    # Gingerbread War 为纯游戏；Notedux MCP 为纯 MCP 服务落地页、
    # 无浏览器可用界面。均非即开即用工具，不封各自整域
    "https://ginger.tinq.dev?src=hn",
    "https://ginger.tinq.dev",
    "https://mcp.notedux.com",
    # 2026-12-17 01:37 CST 轮新到 6 条人工审补封 4 条（精确链接）：
    # Pocket Models 与 LUNE 为纯游戏；Panel Club 为喜剧节目目录；
    # Audiophile.fm 为电台聆听页。均非即开即用工具，不封整域
    "https://pocketmodels.riskgaming.com/welcome",
    "https://lunefps.com",
    "https://panelclub.my/index",
    "https://audiophile.fm",
    # Apmix 为纯 AI API 网关平台，无在线工具，精确链接封禁
    "https://apmix.ai",
    # 2026-12-17 01:07 CST 轮新到 4 条人工审补封（精确链接）：
    # DAWG 为互动论文/教程页；Hushfall 为 68 张地图的 FPS 纯游戏；
    # lkuffo 为个人在手机上跑语义搜索的实验记录页。均非即开即用
    # 工具，精确链接封禁，不封各自整域
    "https://galatheus-labs.github.io/dawg/paper/tutorial.html",
    "https://sumosizedginger.github.io/Hushfall",
    "https://www.lkuffo.com/duckdb-vector-search-on-phone",
    # 2026-12-17 00:07 CST 轮新到 8 条人工审补封（精确链接）：
    # Word Spies 为与 LLM 多模态能力比拼的纯游戏；Stanfordbunny
    # 为域名出售互动商店；Silencio 超市为多人推购物车的趣味
    # 页面；CreatorPing 排行榜为扫描结果数据页。均非即开即用
    # 工具，精确链接封禁，不封各自整域
    "https://wordspies.com/images",
    "https://stanfordbunny.com",
    "https://silencio.es/supermarket",
    "https://creatorping.online/leaderboard",
    # 2026-12-16 20:07 CST 轮：Die by the Sword style game 为
    # 纯游戏（WebGL 骑士竞技场）；Picture of the Day 为每日
    # 图片内容查看页，均非即开即用工具，精确链接封禁，
    # 不封 gamedevpl.github.io 与 learntosolveit.com 整域
    "https://gamedevpl.github.io/gdc/sword-control",
    "https://picture.learntosolveit.com",
    # 2026-12-16 19:07 CST 轮：PE Island Style 为按语言
    # 着色的资源/讲解页，非即开即用工具，精确链接封禁
    # （全库仅命中本条，不封 perpetual.education 整域）
    "https://perpetual.education/resources/island-style",
    # 同轮 Ignlab 批量补封（精确链接）：Pixel Wars 为
    # 付费像素广告墙；AI Release QA 为 Shopify 付费
    # 离线产品页；NEO 为 B2B 销售软件落地页。各仅
    # 命中本条，不封整域
    "https://makemecurious.com/pixel-wars",
    "https://pyymjg-u7.myshopify.com/products/ai-release-qa-professional",
    "https://ptechpartners.com/ai-revenue-platform",
    "https://www.ptechpartners.com/ai-revenue-platform",
    # 同轮积压第二批：RateProof 为付费 Excel 工作簿
    # 产品页，非浏览器工具，精确链接封禁
    "https://kws001122-cpu.github.io/rateproof",
    # 2026-12-16 18:07 CST 轮：Order Reconciliation 500 的
    # patch-papyrus 子域与今日已收录的 chain-search 子域为同一
    # 工具同批重复投稿（同标题、同发布时间），精确链接封禁
    # 重复条，保留先收录的一条；不封 ship.place 整域
    "https://patch-papyrus-h6jsn.ship.place",
    # 2026-12-16 16:37 CST 轮：The Illustrated Guide to SVG 为图文
    # 教程/指南页，非即开即用工具，精确链接封禁（全库仅命中本条）
    "https://xfq.github.io/svg-tutorial",
    # 2026-12-16 15:37 CST 轮新到 40 条人工审补封（精确链接）：
    # Chinese Bestiary 为山海经内容/参考站；Klaila 为按摩师预约目录；
    # TradingDays.ai 为纯 API 平台；Snowbistro 为滑雪运营商比价目录；
    # JuicedResume /employers 为雇主服务落地页；Honey & Thyme 为
    # 食谱内容页；PRICELESS 为照片观察小游戏私测页。全库各仅命中
    # 本条，0 误伤
    "https://chinesebestiary.com",
    "https://klaila.app",
    "https://tradingdays.ai",
    "https://snowbistro.com",
    "https://juicedresume.com/employers",
    "https://honey-thyme.pages.dev",
    "https://priceless-private-beta.netlify.app",
    # 同轮二次生成新放行 2 条补封：ComparaAsesorías 为西班牙
    # 会计/税务顾问比价目录；CLSkillsHub 为需下载安装的 Claude
    # 技能包站，均非浏览器即开即用工具
    "https://comparaasesorias.com",
    "https://clskillshub.com",
    # 2026-12-16 15:07 CST 轮新到自查补封（实测确认）：
    # Leadalf（leadalf.com 首页，MakerHunt 新到、混入热点榜）
    # 是 AI 销售获客 SaaS 服务落地页，须注册使用、无即开即用
    # 工具；其 /free-tools/ 子页是真工具，故只精确拦首页链接、
    # 不封整域。全库 8737 条仅命中本条，0 误伤
    "https://leadalf.com",
    # 2026-12-16 12:07 CST 主聊补封：Ballistik（ballistik.io）
    # 是浏览器足球对战纯游戏。Genjutsu AI 与 Smew AI 为浏览器
    # 视频工具，保留补翻译
    "https://ballistik.io",
    # 2026-12-16 06:07 CST 轮精确封禁：Proof 须连接 Stripe 账号才能生成
    # 牵引力页、无直接可用工具；Mosaio 为纯 API/MCP 文件处理平台、首页
    # 只是 JS 空壳。全库各仅命中本条
    "https://proof.arsalandev.studio",
    "https://www.mosaio.com",
    # 2026-12-16 04:37 CST 主聊补封（精确链接，不封域名）——
    # 本轮又被执行风险检查拦下，主聊手动生成后核查：Trolley
    # （trolley.dantarcti.ca）是骑购物车下坡的纯游戏；Torii
    # Defense（torii.gamercity.io）是塔防纯游戏。Elixiary 与
    # CapLeak 实测为浏览器工具，保留补翻译
    "https://trolley.dantarcti.ca",
    "https://torii.gamercity.io",
    # 2026-12-16 03:37 CST 主聊补封（精确链接，不封域名）——
    # 本轮又被执行风险检查拦下，主聊手动生成后核查新到 4 条全拦：
    # PlotterPal 链接落到个人项目列表页；Shaker 是声学游乐场玩具；
    # PokeWatch 是宝可梦卡牌资讯页；lazybuild/human 是五题
    # 人类分数测评（问卷类）
    "https://www.grahamwahlberg.com/projects/PlotterPal/index.html",
    "https://douglastarr.com/shaker",
    "https://pokewatch-silk.vercel.app",
    "https://lazybuild.xyz/human",
    # 2026-12-16 02:37 CST 主聊补封（精确链接，不封域名）——
    # 本轮被执行风险检查拦下，主聊手动生成后核查新到 4 条全拦：
    # BetterHacker 是 Hacker News 阅读器（新闻阅读不是工具）；
    # proof-and-cipher/alarms 是比特币风险指标看板（只读展示）；
    # NeonTerm 是 DOS 串口终端（需下载）；Entrpy/explore 是
    # AI 记忆服务探索页（服务页非浏览器工具）
    "https://labs.anaskhan.me/betterhacker",
    "https://proof-and-cipher.plainchili3.chatgpt.site/alarms",
    "https://luke8086.dev/neonterm",
    "https://entrpy.dev/explore",
    # 2026-12-16 00:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 6 条逐条实测后拦下 4 条：Matchday '96
    # （matchday96.surge.sh）是 Sensible World of Soccer 的网页
    # 复刻，纯足球游戏，标题门同步加 soccer clone 规则；
    # ELI5 bot（eli5bot.com）须安装 GitHub App 到仓库才能用，
    # 网页只是介绍与定价页；Bright Sprouts Academy
    # （brightsproutsacademy.com）是辅导与升学咨询机构营销站，
    # 模拟考在需账号的门户里，首页本身不是工具；Topiki
    # （topiki.ai）是教在本机跑本地 AI 的互动教程，真正跑模型
    # 须按指引在自己电脑上安装 llama.cpp 与模型，网页内没有
    # 能直接用的工具。离线验过全库 9652 条，四域名各仅命中
    # 本条，soccer clone 只命中 Matchday '96 一条，0 误伤。
    # 同轮 Universal Code Maker（浏览器本地生成二维码与条码、
    # 带标签与指南）与 Tunerva（90 年代时钟收音机网页版，
    # 电台/播客/EQ 均在浏览器里用）实测为可直接用的网页
    # 工具，保留并补翻译
    "https://matchday96.surge.sh",
    "https://www.matchday96.surge.sh",
    "https://eli5bot.com",
    "https://www.eli5bot.com",
    "https://brightsproutsacademy.com",
    "https://www.brightsproutsacademy.com",
    "https://topiki.ai",
    "https://www.topiki.ai",
    # 2026-12-15 23:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 6 条逐条实测后拦下 3 条：Mango
    # （mango.keivalya.com）是开源机器人设计智能体框架，须在本地
    # 配 Claude Code/Codex 等编码 CLI 运行，网页只有产品图与
    # 一句口号，点开没有能在浏览器里直接用的工具；Sacredline
    # （lucaritivoi.github.io/sacredline）须在本地仓库里跑
    # npx sacredline 才生成 Git 历史时间线，网页本身只是演示
    # 空壳；Stampd（stampdhq.com）是 Slack 审批机器人，须点
    # Add to Slack 安装到工作区才能用，网页只是介绍页。离线验
    # 过全库 9772 条，三域名各仅命中本条，0 误伤。同轮 Web8
    # （免账号无代码建站并导出代码）、Pastlas（公元前 3000 年
    # 至今的交互历史地图）、estockes 交易规则记分牌（可自跑
    # 回测）实测为可直接用的网页工具，保留并补翻译
    "https://mango.keivalya.com",
    "https://www.mango.keivalya.com",
    "https://lucaritivoi.github.io/sacredline",
    "https://www.stampdhq.com",
    "https://stampdhq.com",
    # 2026-12-15 22:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 6 条逐条实测后拦下 4 条：Epotli（epotli.com）是
    # 3–8 岁儿童教育游戏合集、Lasso（lasso.earth）是每日地图
    # 套圈游戏、Guesseo（guesseo.com）是猜经典作家名言的文学
    # 问答游戏，三条均为纯游戏；Oaza（oaza.one）是 Linux/Mac/
    # Windows 原生桌面应用，网页提供下载试用与购买授权，点开
    # 没有能在浏览器里直接用的工具。离线验过全库 9850 条，
    # 四域名各仅命中本条，0 误伤。同轮 CheckedPDF（PDF/扫描件
    # 转 Excel/Word 并逐格核验）与 Steam 积压时长计算器实测为
    # 可直接用的网页工具，保留并补翻译
    "https://epotli.com",
    "https://www.epotli.com",
    "https://lasso.earth",
    "https://www.lasso.earth",
    "https://guesseo.com",
    "https://www.guesseo.com",
    "https://oaza.one",
    "https://www.oaza.one",
    # 2026-12-15 21:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 3 条逐条实测后全部拦下：Nonprofits by Cause
    # （data.charitysense.com/causes）是按类别浏览 223 万非营利
    # 组织档案的目录页；GradeReform（gradereform.org）是大学
    # 评分改革请愿与倡议页，内嵌模拟只是论证材料；Dark Agents
    # （playdarkagents.com）是逻辑推理谜题纯游戏，标题门同步加
    # deduction puzzles 规则。离线验过全库 9917 条，三域名各仅
    # 命中本条，deduction puzzles 命中 2 条全是纯解谜游戏，
    # 0 误伤
    "https://data.charitysense.com/causes",
    "https://gradereform.org/?s=hn-show",
    "https://www.gradereform.org/?s=hn-show",
    "https://gradereform.org",
    "https://www.gradereform.org",
    "https://playdarkagents.com",
    "https://www.playdarkagents.com",
    # 2026-12-15 18:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 2 条逐条实测后拦下 1 条：Minotauris bench
    # （minotauris.app/bench）是桌面智能体（macOS/Windows）的
    # 跑分报告页，只展示 10 个任务的通过率与耗时，复现须在本地
    # 跑，网页本身没有能直接用的工具，按报告页/桌面应用拦；
    # 离线验过全库，该链接仅此 1 条，0 误伤。同轮
    # removebackground.me（每天免费 3 张全分辨率 PNG 去背景、
    # 无水印免登录）实测为可直接用的网页工具，保留并补翻译
    "https://www.minotauris.app/bench",
    "https://minotauris.app/bench",
    # 2026-12-15 17:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 2 条逐条实测后拦下 1 条：Nuv1（nuv1.com）是 DIY
    # 口袋 AI 伴侣，须自购 Waveshare 圆形触摸屏开发板、刷入固件，
    # 再配手机 App 才能用，网页只是产品介绍，点开没有能在浏览器
    # 里直接用的工具，按硬件/需安装拦，已混入本轮热点榜第 2 位。
    # 同轮 HueYak（hueyak.com，AI 无缝图案生成器，带平铺拼接
    # 检查）实测为可直接用的网页工具，保留并补翻译
    "https://nuv1.com",
    "https://www.nuv1.com",
    "https://nuv1.com/?ref=producthunt",
    "https://www.nuv1.com/?ref=producthunt",
    # 2026-12-15 15:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 11 条逐条核查后拦下 1 条：RituStudio（rituart.com）
    # 是凤凰城画家的工作室与画廊站，展示、售卖抽象画作并介绍
    # 书籍播客，点开没有能在浏览器里直接用的工具，按画廊/商店
    # 拦，已混入本轮热点榜。离线口径：该域名仅本条，0 误伤。
    # 同轮其余 10 条（NEET 录取预测、球场预订、预约管理、CMA
    # 刷题、孟加拉历、在线计数器、爱情故事动画生成、字体搭配、
    # 追踪 ID 反查、Shopify 毛利检查）均为可直接用的网页工具，
    # 保留并补翻译
    "https://rituart.com",
    "https://www.rituart.com",
    # 2026-12-15 15:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 28 条逐条核查后拦下 2 条：Talemiro（talemiro.com）
    # 是土耳其小商家 WhatsApp 助手，任务/报价/预约都在 WhatsApp
    # 对话里完成，网页只是介绍与开通入口，点开没有能在浏览器里
    # 直接用的工具；Naizi（naizi.online）是俄语学生语音 AI 家教，
    # 首页只有介绍与“获取邀请”，点开用不了工具本身。离线验过
    # 全库，两域名各仅命中本条，0 误伤。同轮 TalePie（免费生成
    # 个性化故事书封面）、FruClip（AI 短视频生成器）、EcomPilot
    # （可试用的在线店铺自动化服务）保留
    "https://talemiro.com",
    "https://www.talemiro.com",
    "https://naizi.online",
    "https://www.naizi.online",
    # 2026-12-15 09:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 3 条逐条核查后拦下 1 条：Jopa
    # （vovala14.github.io/Jopa）自述是 ComfyUI 的前端，页面
    # 明示 DEMO MODE、示例媒体不会变、提示词不发送到任何地方，
    # 真正生成须自备 ComfyUI 后端，点开没有能直接用的工具，
    # 按演示壳/需本地后端拦，只拦这一条链接、不封 github.io。
    # 同轮 Image Size Finder（浏览器本地批量查图片像素/体积/
    # DPI，文件不上传）实测为可直接用的工具，保留；AI Exporter
    # Hub 摘要自述浏览器扩展，已被简介门拦下未上榜
    "https://vovala14.github.io/Jopa",
    # 2026-12-15 07:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 4 条逐条核查后拦下 1 条：Renference 链到 Radicle
    # 代码仓库页（radicle.dpc.pw/nodes/.../rad:...），讲的是在
    # 本地 R9700 显卡上跑 Qwen4-35B 推理，须在自己硬件上运行，
    # 不是点开就能在浏览器里用的工具，按仓库页/需本地运行拦；
    # browser.open 对该页无可读文本，按链接形态与信源摘要判定。
    # 离线验过全库 9849 条，radicle 链接仅此 1 条，0 误伤。
    # 同轮 BlurVideoOnline（浏览器本地给视频人脸/车牌打码）、
    # N-fold（托管的 MCP 智能体群聊）、Waarning（免账号邮箱
    # 泄露查询）实测均为可直接用的工具，保留
    "https://radicle.dpc.pw/nodes/radicle.dpc.pw/rad:z2L45WkPes8KgaUZxLP1x27buvydm",
    # 2026-12-15 05:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 3 条逐条实测后拦下 2 条：TwoStrangers
    # （twostrangers.live）是匿名陌生人文字聊天站，带破冰小游戏，
    # 属社交聊天不是工具；SVG that boots Linux
    # （svglinux.pages.dev）是猎奇演示页，点开要往浏览器里下载
    # 114 MB 的 SVG 才能启动极慢的 Linux 虚拟机，作者自述
    # pointless，不是能直接用的工具
    "https://twostrangers.live",
    # 2026-12-15 主聊补封：twostrangers.org 与 .live 是同一匿名
    # 陌生人聊天站（文案一字不差），12-12 曾误报为新工具，
    # 同口径精确封禁并清归档残留
    "https://twostrangers.org",
    "https://www.twostrangers.org",
    "https://svglinux.pages.dev",
    # 2026-12-15 04:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到条目逐条实测后拦下 2 条：Māheśvara-7
    # （huggingface.co/spaces/akulasairohit/sanskrit-nlp-leaderboard）
    # 是静态排行榜/基准评测页，展示分词器评测结果、复现须本地跑
    # python 脚本，网页本身没有能直接用的分词工具，本轮已混入
    # 热点榜，只拦这一条链接、不封 huggingface.co（能直接玩的
    # Spaces 仍可收）；Innocito（innocito.com）重生成时新到，
    # 实测是企业数字工程服务公司站（产品工程、云与 DevOps、
    # 质量工程等服务，约电话咨询），不是点开能用的工具
    "https://huggingface.co/spaces/akulasairohit/sanskrit-nlp-leaderboard",
    "https://innocito.com",
    "https://www.innocito.com",
    # 2026-12-15 02:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 5 条逐条 browser.open 实测后拦下 2 条：Cat Home
    # Simulator（dthree.github.io/cat-home-simulator）是浏览器里
    # 养猫的模拟玩具，纯游戏，按“纯游戏不算工具”拦（只拦这一条
    # 链接，不封 github.io）；History in Podcasts
    # （history.allr.cat）是按年代排的历史播客内容目录加电台，
    # 本身不提供能直接用的工具，按目录页拦，标题门同步把
    # “a directory of”放宽为“directory of”（离线验过全库
    # 9823 条，命中 6 条全是目录站，0 误伤）。同轮
    # eigenEnterprise 标题写“on your VPS”，实测是站方托管的
    # 在线工作台（前两人免费、注册即用），保留
    "https://dthree.github.io/cat-home-simulator",
    "https://history.allr.cat",
    # 2026-12-15 01:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮清 20 条缺翻译归档条目，逐条 browser.open 实测后拦下 3 条：
    # TANHURAM（tanhuram-newspaper.com）是马拉地语数字报纸，读新闻
    # 不是工具；AI Agents Marketplace（trillionagent.com）自述是
    # AI 智能体目录/市场站，按分类浏览搜索，没有能直接用的工具；
    # NonnaMail（nonnamail.app）首页只有产品介绍与 "Join the
    # waitlist"，点开用不了工具本身。离线验过全库 9821 条，
    # 三个域名各仅命中本条，0 误伤
    "https://tanhuram-newspaper.com",
    "https://www.tanhuram-newspaper.com",
    "https://tanhuram-newspaper.com?ref=smollaunch",
    "https://trillionagent.com",
    "https://www.trillionagent.com",
    "https://trillionagent.com?ref=smollaunch",
    "https://nonnamail.app",
    "https://www.nonnamail.app",
    "https://nonnamail.app/?ref=smollaunch",
    # 同轮新到 Ashvya Services（ashvyaservices.com）browser.open
    # 实测是印度创业/MSME 融资与合规咨询服务站（政府补贴、注册、
    # 税务合规代办，留资料等专家回电），不是点开能用的工具；
    # 离线验过全库 9823 条，仅命中本条，0 误伤
    "https://ashvyaservices.com",
    "https://www.ashvyaservices.com",
    # 2026-12-15 00:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮 6 条缺翻译条目逐条 browser.open 实测后拦下 2 条：
    # Laws of AI Agents（lawsofagents.ai）是 50 条 AI 智能体经验
    # 法则的阅读/参考站，逐条点开看文章，没有能直接用的工具；
    # Paperstage（paperstage.tech）是 npm 库的演示页，用
    # Markdown 写分层演示须 import renderPage 在自己项目里跑，
    # 网页本身没有可直接创作的编辑器。另 FlashPrompt 简介自述
    # “A browser extension and prompt library”，是浏览器扩展，
    # 由简介门新规则拦下（见 _SUMMARY_BLOCK_RES）。两条均已
    # 混入热点榜
    "https://lawsofagents.ai",
    "https://www.lawsofagents.ai",
    "https://paperstage.tech",
    "https://www.paperstage.tech",
    # 2026-12-14 23:37 CST 轮自查补封（精确链接，不封域名）——
    # DevBeacon（mjanssen.nl/devbeacon）browser.open 实测是 macOS
    # 桌面应用的售卖页：下载 ZIP 拖进 Applications 安装、iOS 版
    # 走 TestFlight，网页本身没有能直接用的工具；标题门同步加
    # mac/macbook notch 规则（离线验过全库 9781 条，标题含
    # mac/macbook notch 共 4 条，全是 Mac 刘海桌面应用，0 误伤，
    # 音频 notch 工具不受影响）；本轮新到已混入热点榜
    "https://www.mjanssen.nl/devbeacon",
    "https://mjanssen.nl/devbeacon",
    # 2026-12-14 22:37 CST 轮自查补封（精确链接，不封域名）——
    # LaunchMori（launchmori.com）browser.open 实测为产品发布
    # 目录站（1327 个产品、按分类浏览投票），本身不提供能直接
    # 用的工具，标题门同步加 "launch directory" 规则（离线验
    # 全库 9773 条仅命中本条）；UVP（uvp.diaporia.com）实测
    # 只有示例报告走读，真正扫描须本地 npm ci 后 node
    # review.mjs 运行、从 GitHub 取独立预览，网页本身没有能
    # 直接用的工具；两条本轮新到均已混入热点榜
    "https://launchmori.com",
    "https://www.launchmori.com",
    "https://uvp.diaporia.com",
    # 2026-12-14 08:37 CST 轮自查补封（精确链接，不封域名）——
    # Compiled（sukipark.com/compiled）browser.open 实测是 Claude
    # Code 插件的落地页：须在 Claude Code 里执行 /plugin
    # marketplace add 与 /plugin install 才能用，插件读本地日志
    # 生成年度回顾卡片，网页本身没有能直接用的工具；简介门与
    # 实测信号同步补插件安装写法（离线验过全库 9601 条，简介
    # 规则只命中本条与 3 条本已被拦的 Claude Code 插件条目，
    # 0 误伤在榜条目）；本轮新到已混入热点榜
    "https://sukipark.com/compiled",
    "https://www.sukipark.com/compiled",
    # 2026-12-14 06:07 CST 日报轮自查补封（精确链接，不封域名）——
    # Website is running on a phone cluster
    # （mobilecaprover.com:8080）实测页面只有一行纯文本
    # “No uri specified”，没有标题、按钮、链接或任何能直接用
    # 的工具；本轮新到已混入热点榜
    "http://mobilecaprover.com:8080",
    "https://mobilecaprover.com:8080",
    "http://www.mobilecaprover.com:8080",
    "https://www.mobilecaprover.com:8080",
    # 2026-12-14 03:07 CST 轮自查补封（精确链接，不封域名）——
    # Understanding Agile（no-bullshit-agile.com/understanding-agile）
    # 标题自述“a scrolling explainer”，browser.open 实测是纯滚动
    # 讲解阅读页：围绕 Work & Feedback 循环分章节讲敏捷、每节挂
    # Read 长文链接，没有能直接用的工具，按文章/讲解页拦；标题门
    # 同步加 "scrolling explainer" 规则（离线验过全库 9587 条，
    # 仅命中本条，0 误伤）；本轮新到已混入热点榜第 2 名
    "https://no-bullshit-agile.com/understanding-agile",
    "https://www.no-bullshit-agile.com/understanding-agile",
    # 2026-12-14 01:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮 2 条新到逐条 browser.open 实测后均拦下：LeadReplies
    # （leadreplies.com）跳转到 coming-soon 页，自述“Coming
    # soon. Very soon.”、还在收尾支付、尚未开放，点开没有能
    # 直接用的工具；2027 Astrology 的链接是
    # /sample-report 付费 30 页 PDF 报告的样品售卖页（$9.99/
    # $19.99 一次性付费、下载 PDF），该链接本身不是能直接用
    # 的工具，只拦这一条链接、不封整个域名；两条本轮新到均已
    # 混入热点榜
    "https://leadreplies.com",
    "https://www.leadreplies.com",
    "https://www.2027astrology.com/sample-report",
    "https://2027astrology.com/sample-report",
    # 同轮第二次生成时新到的 2 条 HN 条目亦实测拦下：
    # prisonerpuzzles.com/switch 是经典 100 囚犯与灯泡谜题的
    # 可玩版（多人模式、排行榜、用 Python 编辑器解谜），纯
    # 谜题游戏、不是工具；driesverb.github.io/nokia 是把一年
    # Nokia Yahoo Finance 帖子编成希腊悲剧的内容可视化作品
    # （点星图看角色关系），是内容浏览、不是能直接用的工具，
    # 只拦这一条链接、不封 github.io；两条均已混入热点榜
    "https://prisonerpuzzles.com/switch",
    "https://www.prisonerpuzzles.com/switch",
    "https://driesverb.github.io/nokia",
    # 2026-12-13 22:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮 8 条新到逐条 browser.open 实测后拦下 5 条语义泄漏：
    # play.agentflit.com 是让 AI 智能体经 MCP/API 抢模拟银行的
    # 纯游戏（排行榜赛季制），浏览器里没有能直接用的工具；
    # Emuly（emuly.xyz）须把提示词贴进编码智能体、在自己的
    # GitHub Codespace 里部署 Android 模拟器（也可 Docker
    # 自托管），不是点开就能用；SimAnyCity
    # （lusob.github.io/simanycity）是用真实 OSM 数据玩
    # SimCity 的纯游戏，只拦这一条链接、不封 github.io；
    # WikiMusic（wikimusic.jointhefreeworld.org）是吉他谱、
    # 和弦、歌词的音乐百科内容站；FRACTRAN Records
    # （siraben.github.io/fractran-records）是 code golf
    # 世界纪录的程序画廊页；5 条本轮新到均已混入热点榜
    "https://play.agentflit.com",
    "https://emuly.xyz",
    "https://www.emuly.xyz",
    "https://lusob.github.io/simanycity",
    "https://wikimusic.jointhefreeworld.org",
    "https://siraben.github.io/fractran-records",
    # 2026-12-13 21:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮 4 条新到逐条 browser.open 实测后拦下 2 条：Asciiverse
    # （asciiverse.sh）是终端游戏目录，自述游戏“installed with
    # one command”须在终端安装，纯游戏且不能在浏览器里直接用；
    # atkachenko.com/tools/directories 是 3,419 个创业目录的清单
    # 页，主体是目录列表加数据集下载与智能体提示词，按目录页拦，
    # 只拦这一条链接、不封 atkachenko.com 整个域名；两条本轮新到
    # 均已混入热点榜
    "https://asciiverse.sh",
    "https://www.asciiverse.sh",
    "https://atkachenko.com/tools/directories",
    "https://www.atkachenko.com/tools/directories",
    # 2026-12-13 17:07 CST 轮自查补封（精确链接，不封域名）——
    # AstraviX（astravix.xyz）标题自述“Our new landing page is
    # live”，browser.open 实测只是公司落地页：介绍理念与旗舰
    # 产品 AstraviX Studio，工具本体在 studio 子域名，链接本身
    # 点开没有能直接用的工具，按营销落地页拦；本轮新到已混入
    # 热点榜
    "https://astravix.xyz",
    "https://www.astravix.xyz",
    # 2026-12-13 16:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮实测探查新通过一批积压条目，browser.open 逐条实测后
    # 拦下 9 条语义泄漏：Joynubi（joynubi.com/account/）是给
    # Windows 的 macOS 风 Dock 桌面应用、链接还是账号页；
    # Yalqen（yalqen.com）是须下载安装的 Chromium 浏览器；
    # Termphin（termphin.dev）是电脑/平板/手机全平台 SSH
    # 客户端应用、须下载；ArtifactKit（artifactkit.dev）靠
    # MCP 接入智能体或自托管套件发布页面，浏览器里没有能
    # 直接用的工具；DocsAlot Support Widget 是把客服挂件
    # 装到自己网站上的集成产品；LittlePost（littlepost.app/
    # make）是下单印刷邮寄实体明信片的服务（同 Wantmade
    # 定制服装电商先例）；The Linked System
    # （aioceanblue.com/agentproof/linked-system）是一篇
    # 13 页 PDF 论文的介绍页；Haikou Bay（haikou.leiping.dev）
    # 是 WebGL2 三维城市实景展示、没有工具功能；Vibe Alloy
    # （vibealloy.app）是给编码智能体用的密钥保险库，须装
    # CLI/SDK 才能用
    "https://joynubi.com/account/?ref=producthunt",
    "https://yalqen.com/?ref=producthunt",
    "https://termphin.dev/?ref=producthunt",
    "https://artifactkit.dev/?ref=producthunt",
    "https://docsalot.dev/ai-support-widget?ref=producthunt",
    "https://littlepost.app/make?ref=producthunt",
    "https://aioceanblue.com/agentproof/linked-system",
    "https://haikou.leiping.dev",
    "https://vibealloy.app",
    # 2026-12-13 13:07 CST 轮自查补封（精确链接，不封域名）——
    # ADayFrom（adayfrom.com）是日记交换社交站：写下自己的一天、
    # 换回一位陌生人的一天，只有社交交换、没有工具功能，按
    # 非工具拦；本轮新到已混入热点榜第 7 条，标题与 HN 摘要
    # 自述确认
    "https://adayfrom.com",
    "https://www.adayfrom.com",
    # 2026-12-13 12:37 CST 轮自查补封（精确链接，不封域名）——
    # Premue My Life（previewmy.live）是人生模拟概念营销页，
    # 自述个性化 AI 模拟器仍在开发中、当前营销页不收集模拟
    # 输入，站上只有手作的概念演示与计划中的付费 pass，
    # 点开没有能直接用的工具，按营销页拦；本轮新到已混入
    # 热点榜，browser.open 实测确认
    "https://previewmy.live",
    "https://www.previewmy.live",
    # 2026-12-14 00:37 CST 主聊补封（精确链接，不封域名）——
    # Virtuzone（virtuzone.com）是迪拜/阿联酋公司注册代办服务，
    # 信源简介自述 business setup，站上没有能直接用的工具，
    # 按服务/营销页拦；00:07 轮新到混入热点榜第 5 位，
    # 该轮被执行风险检查中断未发布，主聊复核后封禁
    "https://virtuzone.com",
    "https://www.virtuzone.com",
    # Half-Life 2 ARM64 移植页（dedicatedtosoftware.com/ports/
    # half-life-2）是游戏移植项目页，需下载运行、且是纯游戏，
    # 按精确链接拦；2026-12-14 00:37 CST 主聊补封，同上
    "https://dedicatedtosoftware.com/ports/half-life-2",
    # 2026-12-13 12:07 CST 轮自查补封（精确链接，不封域名）——
    # Apex Drift Zero（apexdriftzero.com）标题自述“300 km/h
    # browser arcade drift demo (14 tracks, 0 ads)”，是 14 条
    # 赛道的浏览器街机漂移纯游戏，没有工具属性，按游戏口径
    # 一律拦；本轮新到已混入热点榜；标题门同步加“arcade
    # drift”规则（离线验过全库 9493 条，只拦这一条，0 误伤；
    # 裸 drift 不拦，配置漂移类工具标题里常见）
    "https://apexdriftzero.com",
    "https://www.apexdriftzero.com",
    # 2026-12-13 11:37 CST 轮自查补封（精确链接，不封域名）——
    # kanko（afonsopaiva.github.io/kanko）是 Rust 写的本地 Git
    # hook，装进自己仓库在提交前拦密钥泄漏与高风险 diff，页面
    # 只有功能说明与 Releases 下载，点开没有能直接用的浏览器
    # 工具，按需下载安装的本地工具拦；本轮探查通过已混入热点
    # 榜第 3 条，browser.open 实测确认；只拦这一条链接，
    # afonsopaiva.github.io 其他页不受影响；标题门同步加
    # “git hook”规则（离线验过全库 9490 条，命中 2 条全是本地
    # Git hook，0 误伤）
    "https://afonsopaiva.github.io/kanko",
    # 2026-12-13 07:37 CST 轮自查补封（精确链接，不封域名）——
    # SimAnyCity（lusob.github.io/simanycity/sim.html）标题自述
    # “SimCity-style game on real OpenStreetMap cities”，是在真实
    # 城市地图上玩的城市模拟纯游戏，没有工具属性，按游戏口径
    # 一律拦；本轮新到已混入热点榜第 10 条；只拦这一条链接，
    # lusob.github.io 其他页不受影响；标题门同步加 “-style game”
    # 规则（离线验过全库 9483 条，命中 3 条全是纯游戏，0 误伤）
    "https://lusob.github.io/simanycity/sim.html",
    # 2026-12-13 05:07 CST 轮自查补封（精确链接，不封域名）——
    # Nakama UI（nakama.level09.com）是海盗漫画风 UI 组件套件，
    # 用法是把 nakama.css / nakama.js 复制进自己项目，站上只是
    # 组件演示与 markup 说明，按组件库拦（与 heroui.pro、eased.dev
    # 同类）；Verba Ratio（verbaratio.com）是每天推一篇 LessWrong
    # 经典文章的阅读/内容站，点开是读文章、没有能直接用的工具，
    # 按内容页拦；Fabrica Kraft（fabricakraft.com）是按尺寸定制
    # 坐垫、窗帘的电商站，选尺寸面料是为了下单买实物，不是工具
    # 网站，按电商/营销页拦。三条本轮探查通过已混入热点榜，
    # browser.open 实测确认，封禁后重新生成清除
    "https://nakama.level09.com",
    "https://www.verbaratio.com",
    "https://verbaratio.com",
    "https://www.fabricakraft.com",
    "https://fabricakraft.com",
    # 2026-12-13 04:07 CST 轮自查补封（精确链接，不封域名）——
    # Procurement Doctors（procurementdoctors.com）是采购咨询/
    # 顾问服务公司站，首页讲诊断、转型策略与成熟度加速等
    # 咨询 engagement，没有访客点开能直接用的浏览器工具，
    # 按服务/营销页拦；Enigma Vault（enigmavault.io）是面向
    # 企业的数据令牌化与 AI 答案核验平台，核心是 REST API /
    # OAuth2 M2M 集成与 AWS Marketplace，首页是产品营销页，
    # 按纯 API 平台/营销页拦；Kennelbench（kennelbench.pet）
    # 是编码智能体在 18 个版本迭代中 token 成本的基准结果
    # 排行榜，点开是看排名与统计、没有能直接用的工具，按
    # 评测/内容页拦（与 ModelBias consensus-bench 同类）。
    # 三条本轮探查通过已混入热点榜，browser.open 实测确认，
    # 封禁后重新生成清除
    "https://www.procurementdoctors.com",
    "https://procurementdoctors.com",
    "https://www.enigmavault.io",
    "https://enigmavault.io",
    "https://www.kennelbench.pet",
    "https://kennelbench.pet",
    # 2026-12-13 03:07 CST 轮自查补封（精确链接，不封域名）——
    # Hacker News Power Tools（veeragoni.github.io/hackernews-
    # powertools）是给 Hacker News 加暗色主题、AI 摘要与分屏阅读
    # 的用户脚本，HN 帖子自述前置条件是 Tampermonkey，须先装脚本
    # 管理器扩展才能用，链到的页面只是功能展示与说明，与
    # greasyfork.org 用户脚本同类处理；formhint（formhint.com）
    # 是结账表单地址自动补全 API + widget，须注册账号、建 API
    # key 并把脚本片段嵌进自有结账页才能用，站上没有访客点开能
    # 直接用的工具，按“纯 API 平台不收”口径拦（与 invora.dev、
    # modelflare.dev 同类）。两条本轮探查通过已混入热点榜，
    # browser.open 实测确认，封禁后重新生成清除
    "https://veeragoni.github.io/hackernews-powertools",
    "https://formhint.com",
    "https://www.formhint.com",
    # 2026-12-13 01:07 CST 轮自查补封（精确链接，不封域名）——
    # Bureau 99（bureau-99.vercel.app）是单个 HTML 文件的 1983
    # 办公室 FPS 射击游戏，纯游戏、没有工具属性，按游戏口径一律
    # 拦；标题门不加 FPS 规则（FPS 计数/测试是正经工具标题）；
    # ModelBias 的 consensus-bench 是 200 个 AI 模型答题重合率的
    # 实验结果榜，点开是看排名与统计，没有能直接用的工具，按
    # 评测/内容页拦（同站 pelican-on-a-bicycle-test 已于
    # 2026-12-12 23:37 CST 轮封禁）。两条本轮探查通过已混入
    # 热点榜，封禁后重新生成清除
    "https://bureau-99.vercel.app",
    "https://www.modelbias.ai/consensus-bench",
    "https://modelbias.ai/consensus-bench",
    # 2026-12-13 00:07 CST 轮自查补封（精确链接，不封域名）——
    # SomeReading（somereading.com）是开放网络作家的目录与文章
    # 策展站，首页按作家罗列其文章与主题清单，点开是浏览、关注
    # 和收藏阅读内容，没有能直接用的浏览器工具，按目录/内容站
    # 拦；本轮探查通过已混入热点榜，封禁后重新生成清除
    "https://somereading.com",
    "https://www.somereading.com",
    # 2026-12-12 23:37 CST 轮自查补封（精确链接，不封域名）——
    # Kado（kado.so）是面向消费级应用开发者的广告支持型 LLM API
    # 网关，须拿 key 把 base URL 接入自有应用才能用，首页是产品
    # 营销页，没有能直接用的浏览器工具，按 API/营销页拦；
    # ModelBias 的 pelican-on-a-bicycle-test 是 200 个 AI 模型画
    # SVG 鸟的评测画廊与统计报告，点开是看结果，没有能直接用
    # 的工具，按评测/内容页拦。两条本轮探查通过已混入热点榜，
    # 封禁后重新生成清除
    "https://kado.so",
    "https://www.kado.so",
    "https://www.modelbias.ai/pelican-on-a-bicycle-test",
    "https://modelbias.ai/pelican-on-a-bicycle-test",
    # 2026-12-12 20:37 CST 轮自查补封（精确链接，不封域名）——
    # XQc AI Academy（xqc.academy）是粉丝制作的 AI 智能体课程站，
    # 10 个模块 17 个直播片段讲解 swarming/bosses/tokens/resets，
    # 点开是看课学概念，没有能直接用的浏览器工具，按课程/内容站
    # 拦；本轮探查通过已混入热点榜，封禁后重新生成清除
    "https://xqc.academy",
    "https://www.xqc.academy",
    # 2026-12-12 17:37 CST 轮自查补封（精确链接，不封域名）——
    # FlyMilkBear MCP 页（flymilkbear.com/mcp）是把 Apify 数据抓取
    # Actor 接入 Claude/Cursor/ChatGPT/n8n 的 MCP/API 集成说明页，
    # 须在外部客户端里配 MCP 才能用，点开没有能直接用的浏览器
    # 工具，按 API/集成页拦；只拦这一条链接、不封整个域名
    "https://flymilkbear.com/mcp",
    # 2026-12-12 16:37 CST 轮自查补封（精确链接，不封域名）——
    # PdfMaker（pdfmaker.fr）是 HTML 转印刷级 PDF/X 的自托管
    # Docker 服务器，须部署到自有服务器经 REST API 调用，页面
    # 自述 "On-premises Docker server"，点开没有能直接用的
    # 浏览器工具，按“不收自托管工具”拦；本轮探查通过已混入
    # 12-08 日归档，封禁后重新生成清除
    "https://pdfmaker.fr/?ref=producthunt",
    "https://pdfmaker.fr",
    "https://www.pdfmaker.fr",
    # Traki（traki.io）同轮第二次生成时探查通过新上榜：面向
    # pay-per-call 团队的呼叫追踪与线索分发 B2B 平台，首页是
    # 产品营销页，试用须绑卡、还要配追踪号码与买家网络才能
    # 用，点开没有能直接用的浏览器工具，按营销/服务页拦
    "https://traki.io",
    "https://www.traki.io",
    # 2026-12-12 16:07 CST 轮自查补封（精确链接，不封域名）——
    # Qino CMS（schwups.ch/qino）：开源 TypeScript CMS，须自行部署
    # 到自有项目里用，链接指向产品介绍页（演示站在别处），按
    # “不收自托管工具”拦；schwups.ch 本身是建站机构站，只拦这一条
    "https://schwups.ch/qino",
    # 2026-12-12 12:37 CST 轮自查补封（精确链接，不封域名）——
    # 日归档翻译缺口扫描发现 6 条旧条目缺中文，逐个 browser.open
    # 实测：5 条为语义泄漏。Tacit Headphones 是 499 美元无声语音
    # 耳机硬件预售页；Solar Mini 4.5 是 Upstage 模型介绍页，模型
    # 只能走 API 或下载权重自托管；Altertable 是数据平台营销页，
    # 须接数据源后经 SQL/API/MCP 使用；Hronika 须把 TypeScript
    # SDK 或 REST API 集成进自有智能体；BetterToken 是 API 网关，
    # 须建 key 后接入本地工具。五者点开都没有能直接用的浏览器
    # 工具。余下 PaperAnimationLab 为真浏览器动画编辑器，已补
    # 中英翻译保留。
    "https://www.tacit.ai/headphones?ref=producthunt",
    "https://www.upstage.ai/solar-llms?ref=producthunt",
    "https://altertable.ai/?ref=producthunt",
    "https://www.hronika.io/?ref=producthunt",
    "https://bettertoken.ai",
    # 2026-12-12 09:37 CST 轮自查补封（精确链接，不封域名）——
    # Koopman Edge Shield（lab.bangsaenai.com）是跑在 Jetson Nano
    # 上的自托管 DDoS 防御，页面为宣言与状态展示，须 pip install
    # 到自有硬件，点开没有能直接用的浏览器工具，按自托管/安装
    # 工具拦；本轮实测探查 403 未上榜，封禁防后续探查通过后泄漏
    "https://lab.bangsaenai.com",
    # 2026-12-12 08:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 4 条中 3 条语义泄漏，源站摘要与页面实测确认：
    # Hunger Games Simulator（hunger-games-simulator.com）是粉丝
    # 自制的饥饿游戏文字模拟 + 3D 生存游戏，纯游戏，按“纯游戏
    # 不算工具”拦（本轮已混入热点榜第 1 位）；ZeroTB
    # （zerotb.ai）是面向 25–250 人公司的合规控制运营服务，
    # 软件加团队支持、页面只有 Talk to our team 与八周 Pilot
    # 介绍，点开没有能直接用的工具，按营销/服务页拦；BestTTS
    # （besttts.org）页面自述为 TTS 模型 directory，浏览对比
    # 模型目录与评测，不是能直接用的 TTS 工具，按目录页拦。
    # 三条均只拦精确链接、不封域名；同轮 Vibe Kids 是儿童用
    # 自然语言做 3D/2D 游戏的创作工具，属带工具属性，保留
    "https://hunger-games-simulator.com",
    "https://www.hunger-games-simulator.com",
    "https://www.zerotb.ai",
    "https://zerotb.ai",
    "https://besttts.org",
    "https://www.besttts.org",
    # 2026-12-12 05:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 6 条中 3 条语义泄漏，标题与 HN 摘要已自述：
    # Trust me bro（trustissues.fun）是与陌生人玩 60 秒真假话的
    # 纯游戏；Guess three words（todayinthree.com/today）是猜三词
    # 揭晓日期冷知识的词汇纯游戏；Box2D fluids
    # （birchlabs.co.uk/mizuha-cosmos）是 Mizuha's Pocket Cosmos
    # 流体物理沙盒观光演示，摘要自述无目标、纯游览，属游戏/演示
    # 不是工具。三条均按“纯游戏不算工具”口径一律拦，只拦精确
    # 链接、不封域名
    "https://trustissues.fun",
    "https://todayinthree.com/today",
    "https://birchlabs.co.uk/mizuha-cosmos",
    # 2026-12-12 05:07 CST 轮自查补封（精确链接，不封域名）——
    # Redhook's Revenge II（redhook.specr.net）是 1993 年 DOS 海盗
    # 问答棋盘游戏的官方续作，页面自述为 trivia board game，
    # 在浏览器里用 DOSBox 直接玩，属纯游戏、不是能直接用的工具，
    # 按“纯游戏不算工具”口径一律拦；本轮已混入热点榜第 2 位
    "https://redhook.specr.net",
    # 2026-12-12 03:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 4 条中 3 条语义泄漏，实测确认：
    # HeadStart（headstart.decoupled.cam/announcement）是 Windows/
    # Linux 桌面应用的发布公告长文，页面明写 Download and run，
    # 须下载安装才能用（网页上只有摄像头追踪小演示），按“不收
    # 下载安装类/文章”拦；PDF Hound 示例页
    # （pdfhound.com/examples/pdf-teardown）是 PDF 无障碍修复的
    # 交互式讲解/示例页，访客只能浏览修复前后对照、不能处理
    # 自己的 PDF，不是能直接用的工具，按示例/文章页拦，
    # pdfhound.com 其他页不受影响；Print Place
    # （place.tomgroenwoldt.de）浏览器实测是 r/place 式多人协作
    # 像素画布，画满后由真 3D 打印机打印并直播，核心是放像素
    # 娱乐、没有处理用户任务的工具功能，按“纯游戏不算工具”拦
    "https://headstart.decoupled.cam/announcement",
    "https://pdfhound.com/examples/pdf-teardown",
    "https://place.tomgroenwoldt.de",
    # 2026-12-12 02:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 6 条中 4 条语义泄漏：Allhands.fun（allhands.fun）
    # 是远程团队休息用的 5 分钟小游戏合集，HN 摘要自述为 games，
    # 按“纯游戏不算工具”拦；Zen Garden（zen-garden.app）是
    # 抽牌拼禅意花园的 gamified app，HN 摘要自述，同拦；
    # Car-Forum（car-forum.hesamian.com）是车主讨论论坛，内容
    # 社区不是工具；Get OpenAI's Patented Scrolling
    # （kylestanfield.com/gpt-scroll）是讽刺 ChatGPT 滚动故障的
    # 戏仿落地页，卖点是 npm install 的开发者库，浏览器实测本页
    # 没有处理用户内容的工具功能，按玩笑/演示页 + 须安装库拦，
    # 只拦这一条，kylestanfield.com 其他页不受影响
    "https://www.allhands.fun",
    "https://zen-garden.app",
    "https://car-forum.hesamian.com",
    "https://kylestanfield.com/gpt-scroll",
    # 2026-12-12 00:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 5 条中 3 条语义泄漏，browser.open 逐条实测确认：
    # AudioEngBench（continuo.fm/benchmark）是 AI agent 多麦克风
    # 混音基准的报告/结果页，访客在页面上没有任何能直接用的
    # 工具，按“只收能直接用的工具网站”拦（continuo.fm 其他页
    # 不受影响）；Name 100 Men Challenge
    # （name100challenge.com/men）是 12 分钟说出 100 位名人
    # 男性的限时回忆纯游戏，按“纯游戏不算工具”拦；
    # Rely（think-twice.me/public/rely/beta）是 Factorio 类
    # 工厂建造纯游戏，HN 摘要自述“enjoy the full game”，同拦
    "https://continuo.fm/benchmark",
    "https://name100challenge.com/men",
    "https://think-twice.me/public/rely/beta",
    # 2026-12-11 23:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 11 条中 4 条语义泄漏，browser.open 实测确认：
    # Fmulder.net（fmulder.net）是 X-Files 粉丝档案站（218 个案件
    # 文件查询），内容站不是工具；Frontpage Science
    # （frontpagescience.com）是按领域聚合 HN 讨论的科研论文
    # 聚合站（页面无可抽取文本，标题已自述），内容聚合不是工具；
    # Unplug Stays（unplugstays.com）是国家公园周边 7,162 处住宿
    # 的评分目录/列表站，目录页不是工具；Contexa Faith
    # （contexa-faith.pages.dev）是 240 个宗教传统关系的可视化
    # 信息地图，只能浏览内容、没有完成任务的工具功能
    "https://www.fmulder.net",
    "https://frontpagescience.com",
    "https://unplugstays.com",
    "https://contexa-faith.pages.dev",
    # 2026-12-11 22:37 CST 轮自查补封（精确链接，不封域名）——
    # Synkopa（miskibin.github.io/synkopa）是免费开源桌面 DAW 的
    # 产品介绍/下载页，页面标注 Windows/macOS/Linux 并提供
    # Download 按钮，浏览器实测没有可操作的 DAW 界面，须下载
    # 安装桌面软件，按“不收下载安装类”拦；已混入本轮热点榜；
    # 只拦这一条，github.io 其他页不受影响
    "https://miskibin.github.io/synkopa",
    # 2026-12-11 18:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到条目中 5 条语义泄漏，browser.open 逐条实测（Nitro
    # Cities 页无可抽取文本，标题与 HN 摘要已自述为驾驶游戏），
    # 离线验过全库，每条仅命中自身，0 误伤：
    # TrovePin（trovepin.com）是 GTA 6 游戏攻略/互动地图站（车辆、
    # 武器、收集品点位、作弊码、保险箱密码），按游戏攻略站拦；
    # Vk-evolve（accursedgalaxy.github.io/vk-evolve）是 Vulkan
    # 着色器调优指南与补丁页，须在本地跑 llama-bench CLI 并装
    # skill，不是浏览器里能直接用的工具；
    # Botarium（botarium.org）是蜜罐机器人“野外图鉴”内容站
    # （prototype），没有可直接用的工具界面；
    # Nitro Cities（nitrocities.com）是在奥克兰/Bondi 真实地图上
    # 的特技驾驶纯游戏，按“纯游戏不算工具”拦；
    # Monid Free Social API（monid.ai/lp/free-social-api）是纯
    # API 平台落地页（一个 key 调 Reddit/TikTok/YouTube 接口、
    # 给 agent 装 SKILL.md），没有浏览器工具界面，同纯 API 口径拦
    "https://trovepin.com",
    "https://accursedgalaxy.github.io/vk-evolve",
    "https://botarium.org",
    "https://nitrocities.com",
    "https://monid.ai/lp/free-social-api",
    # 2026-12-11 16:37 CST 轮自查补封（精确链接，不封域名）——
    # BYDFi（www.bydfi.com）是加密货币交易所（现货/合约交易平台，
    # 须开户入金交易），browser.open 实测首页为交易所营销与行情页，
    # 不是点开就能用的工具网站，按语义泄漏拦；全库仅命中自身 1 条
    "https://www.bydfi.com",
    # 2026-12-11 16:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到条目中 5 条语义泄漏，browser.open 逐条实测确认：
    # Nitrobase（nitrobase.app）是自托管 PaaS/BaaS 控制面板，须在
    # 自己的 VPS 上 curl 安装脚本部署 Supabase 等，按“不收自托管/
    # 下载安装类”拦；SKYWALL（bittrbyte.com）是 OS 级数字限制技术
    # 的专利授权招商页，点开没有任何能直接用的工具；Koyal TTS
    # （plivo.com/text-to-speech）是语音智能体 TTS API 页，只能听
    # 预置样例，自己输入文字“即将开放”，须注册拿 API key，按
    # “纯 API 平台”拦；Brandfetch for ChatGPT 是 ChatGPT 插件安装
    # 页（Install plugin），不是独立的工具网站；Claude Explore
    # （claude.ai/explore）是 Claude 作品画廊/发现页，浏览器实测
    # 只有精选、分类与合集列表，页面本身没有可直接用的工具界面，
    # 按“不收目录页”拦（只拦这一条，claude.ai 其他页不受影响）
    "https://claude.ai/explore?ref=producthunt",
    "https://nitrobase.app/?ref=producthunt",
    "https://www.bittrbyte.com/?ref=producthunt",
    "https://www.plivo.com/text-to-speech/?ref=producthunt",
    "https://chatgpt.com/plugins/plugin_asdk_app_6afbfd0f8db481918024b631e7ac2bc7?ref=producthunt",
    # 2026-12-11 15:37 CST 轮自查补封（精确链接，不封域名）——
    # Word Relay（hitgames.io/games/word-relay）是每日单词阶梯纯游戏：
    # 每次改一个字母凑成四字母词，从起始词走到目标词，没有任何工具
    # 属性，按“纯游戏不算工具，一律拦”拦；已混入本轮热点榜；只拦
    # 这一条，hitgames.io 其他页不受影响
    "https://hitgames.io/games/word-relay",
    # 2026-12-11 15:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 41 条中 6 条语义泄漏，browser.open 逐条实测确认，
    # 离线验过全库 9,069 条，每条仅命中自身，0 误伤：
    # Nero AI for PC（pcai.nero.com）是 PC 桌面图片/视频放大软件
    # 售卖页（Buy Now），点开没有浏览器工具，按“不收下载安装类”拦；
    # DereScan（derescan.com）是 16 题动漫 dere 类型性格测评，
    # 站方自述“personality quiz made for fun”，不是工具；
    # Where To Submit（wheretosubmit.org）是 1,885 个外链/发布站点
    # 目录，按“不收目录页”拦；
    # VezAPI（vezapi.com）是纯 API 平台（建 key、发请求调模型），
    # 没有浏览器工具界面，同 SinoGate 口径拦；
    # Unsettled Questions（sophia.forth.ink）是哲学问题/故事/书单
    # 阅读内容站，不是工具（forth.ink 其他子域工具不受影响）；
    # Quoteseason（quoteseason.com）是雇主医保计划续保线索数据订阅
    # （月费名单 + 电话），同 Motor Carrier Leads 口径按售卖页拦
    "https://pcai.nero.com",
    "https://derescan.com",
    "https://wheretosubmit.org",
    "https://vezapi.com",
    "https://sophia.forth.ink",
    "https://quoteseason.com",
    # 2026-12-11 10:37 CST 轮自查补封（精确链接，不封域名）——
    # SinoGate（sinogate.ai）是中国大模型 API 网关：站方自述“One API,
    # high-speed access”“Call through the OpenAI-compatible API”，站
    # 上没有能直接在浏览器里用的工具界面，只有注册、买 credits、建
    # API key、调 API，另有 Codex 插件与 MCP 接入——同 DataXAPI、
    # Sublyx 口径，纯 API 平台一律拦；已混入本轮热点榜；只拦这一条
    "https://sinogate.ai",
    # 2026-12-10 23:07 CST 轮自查补封（精确链接，不封域名）——
    # Haven（havenweb.org 根地址）是自托管私人博客 + 订阅阅读器：
    # 实测页上明写“free for you to run on your own server”“run it
    # on a Raspberry Pi”，须自己部署服务器才能用，另有每月 5 美元
    # 的代托管服务，点开没有任何能直接在浏览器里用的工具界面，
    # 按“不收自托管工具”拦；已混入本轮热点榜第 19 名；只拦这一条，
    # havenweb.org 其他页不受影响；离线验过全库 8,911 条，仅命中
    # 本条，0 误伤
    "https://havenweb.org",
    # 2026-12-10 23:07 CST 轮自查补封（精确链接，不封域名）——
    # Magic Mixtures（magicmixtures.com 根地址）是放松类液体分类
    # 益智纯游戏：浏览器实测打开即 LEVEL 1，5 支试管按颜色整理液体
    # 通关，只有 Undo/Restart/Sound 按钮，没有音轨、乐器、节拍或混音
    # 台等任何工具属性，标题自称“relaxing game with piano and magic”
    # 也是游戏，按“纯游戏不算工具，一律拦”拦；已混入本轮日归档；只拦
    # 这一条，magicmixtures.com 其他页不受影响；离线验过全库 8,911 条，
    # 仅命中本条，0 误伤
    "https://www.magicmixtures.com",
    # 2026-12-10 22:37 CST 轮自查补封（精确链接，不封域名）——
    # DockReceipt（getdockreceipt.com 根地址）是 CLI 发版审计工具
    # （dockreceipt scan 跑在 CI 里，须下载安装），首页只是营销页 +
    # 定价，点开没有任何能直接在浏览器里用的工具界面，按“不收下载
    # 安装类工具 / 不收营销页”拦；只拦根地址，/verify 在线验签页是
    # 能直接在浏览器里用的工具，信源直接链到时仍可收；离线验过全库
    # 8,899 条，仅命中本条，0 误伤
    "https://getdockreceipt.com",
    # 2026-12-10 17:07 CST 轮自查补封（精确链接，不封域名）——
    # The Venue Shortlist（the-venue-shortlist.gosh-pochitalin.chatgpt.site）：
    # ChatGPT 生成的静态页面，curl 实测只有 Cloudflare JS 验证页
    # （Just a moment...），点开无可用工具，按“不是工具网站”拦；只拦
    # 这一条，chatgpt.site 是共享托管域，绝不封整个域名
    "https://the-venue-shortlist.gosh-pochitalin.chatgpt.site",
    # 2026-12-10 16:37 CST 轮自查补封（精确链接，不封域名）——
    # Arena AI Race 2026（arena.ai/ai-race-2026）是“谁将赢得 AI 竞赛”
    # 投票页 + 排行榜 + 时间线，只有投票互动，没有任何能直接用的工具，
    # 按“不是工具网站”拦。只拦这一条，arena.ai 主站（模型对比竞技场）
    # 不受影响；2026-12-10 00:07 轮入库后一直缺翻译；离线验过全库
    # 8806 条，仅命中本条，0 误伤
    "https://arena.ai/ai-race-2026?ref=producthunt",
    # 2026-12-10 16:07 CST 轮自查补封（精确链接，不封域名）——
    # Tavus PAL Portal（www.tavus.io/kiosk）是实体 AI 自助终端硬件产品：
    # 实测页上通篇是透明 OLED 触屏、定向麦克风、深度摄像头等硬件参数与
    # “Request a kiosk”“先电话沟通再报价”，点开没有任何能直接在浏览器
    # 里用的工具界面，按“不收营销页/硬件产品页”拦。已混入本轮首页时间线；
    # 只拦这一条，tavus.io 其他页不受影响
    "https://www.tavus.io/kiosk?ref=producthunt",
    # 2026-12-10 15:07 CST 轮自查补封（精确链接，不封域名）——
    # LekhaWekha（lekhawekha.com/uk）是外包会计服务营销页：curl 实测
    # 通篇是“白标外包交付、20 小时免费试用、预约电话”的人力服务介绍，
    # 没有任何能直接在浏览器里用的工具界面，按“不收营销页/服务页”拦。
    # 已混入本轮热点榜；只拦这一条，lekhawekha.com 其他页不受影响
    "https://lekhawekha.com/uk",
    # 2026-12-10 14:07 CST 轮自查补封（精确链接，不封域名）——
    # Ultra-wideband pt. 1（awill.co/uwb-pt1）是讲解超宽带原理的互动
    # 科普文章：文末写明“pt 2 coming soon”“thank you for reading
    # drafts of this post”，通篇讲时域频域与脉冲原理，互动滑块只是
    # 配图演示，本身不是能直接用的工具；按“不收文章”拦。已混入本轮
    # 热点榜第 10 名；只拦这一条，awill.co 其他页不受影响
    "https://awill.co/uwb-pt1",
    # 2026-12-10 14:07 CST 轮自查补封（精确链接，不封域名）——
    # Navigators Insights（insights.navigatorslab.com/trends）是跨频道
    # 新闻趋势信号板：聚合新闻、播客与创作者的热点故事与榜单，本质
    # 是新闻站、不是能直接用的工具；按“不收新闻”拦。2026-12-03 入库
    # 后一直缺翻译，本轮自查发现；只拦这一条，
    # insights.navigatorslab.com 其他页不受影响；离线验过全库 8718 条，
    # 两条新封禁仅命中各自目标，0 误伤
    "https://insights.navigatorslab.com/trends",
    # 2026-12-10 13:37 CST 轮自查补封（精确链接，不封域名）——
    # WhenTools（whentools.com 根地址）：curl 实测是纯目录页，页上
    # 只有 12 条链向站内子工具的链接（/sierra/writes/、/tooly/
    # pomodoro/ 等），没有任何能直接用的工具输入界面，按“不收
    # 目录页”口径拦；子工具在各自子路径上，仍可收，只拦根地址
    # 这一条链接，不封 whentools.com 整个域名；已混入本轮及上一
    # 轮热点榜（prev_rank 15），补封后重新生成即从榜单与日归档清除
    "https://whentools.com",
    # 2026-12-10 04:07 CST 轮自查补封（精确链接，不封域名）——
    # HelpRange 数据室演示页（helprange.com/demo?room=ai）：虚拟数据室
    # SaaS 的演示 / 营销页，需邮箱 + 6 位验证码才能进样例间，产品本体是
    # 付费数据室服务（Deal $87/月），站上没有任何能直接用的工具，按
    # “只有营销页没有可用工具”口径拦；只拦这一条链接，不封域名
    "https://www.helprange.com/demo?room=ai",
    # Earthskip（earthskip.com/?place=starbase&trace=hn）：浏览器里 1:1
    # 还原 SpaceX Starbase 的 3D 虚拟世界，只能走动围观、传送、购物、
    # 赚金币，没有转换、生成、编辑、计算等工具功能，与已封的
    # Living Paris 互动 3D 模型同类，且带游戏玩法，按“只收工具网站”
    # 与游戏口径拦；只拦这一条链接，不封域名
    "https://earthskip.com/?place=starbase&trace=hn",
    # 2026-12-10 11:11 CST 轮自查补封（精确链接，不封域名）——
    # Rarest Daily（rarestdaily.com）：每日 trivia 竞猜纯游戏，7 道题、
    # 25 秒一题、按答案稀有度计分，玩的就是游戏本身，没有工具功能，
    # 按游戏口径（纯游戏一律拦）拦；与已封的 Rarest Place 同类；只拦
    # 这一条链接，不封域名
    "https://rarestdaily.com",
    # NexAIz 免费 API 目录（nexaiz.com/free-apis）：“Free APIs directory”，
    # 按使用场景罗列 API 主题、链向各 API 收录页的目录页，本身不是能
    # 直接用的工具，按“不收目录页”口径拦；只拦这一条链接，不封域名
    "https://nexaiz.com/free-apis",
    # 2026-12-10 04:37 CST 轮自查补封（精确链接，不封域名）——
    # Lines to Be Found（linestobefound.com）：读诗、标诗句的诗歌选集站，
    # 内容是诗本身，标注意味社交互动而非工具功能，不是能直接用的工具
    # 网站，按“只收工具网站”口径拦；只拦这一条链接，不封域名
    "https://linestobefound.com",
    # 2026-12-10 07:37 CST 轮自查补封（精确链接，不封域名）——
    # Digital Twin Security（digitaltwinsecurity.ai）：机器人安全测试
    # 服务的纯营销页，通篇是测试案例介绍与 Book a demo，产品本体需
    # 预约演示后经 Python SDK 接入，站上没有任何能直接用的工具，
    # 与已封的 Rokkhe / usefolio.ai 同类，按“售卖页 / 预约演示不收”
    # 口径拦；只拦这一条链接，不封域名
    "https://digitaltwinsecurity.ai",
    # 2026-12-10 07:37 CST 轮日归档自查补封（精确链接，不封域名）——
    # Checkcraft（checkcraft.ru/en）：API 与日志测试桌面应用
    # （Windows/Linux 约 144 MB 安装包下载），页上交互示例只是演示，
    # 工具本体不在浏览器里用，按“需要下载安装的不算”口径拦；只拦
    # 这一条链接，不封域名
    "https://checkcraft.ru/en",
    # ClearFills（clearfills.com）：券商 MCP 前置风控代理，需本地
    # uvx 安装或 Docker 自托管运行，站上只有介绍、文档与定价，没有
    # 能直接在浏览器里用的工具，按“需要下载安装 / 自托管不收”口径
    # 拦；只拦这一条链接，不封域名
    "https://clearfills.com",
    # Living Paris（living-paris.fr）：用开放数据建的巴黎 3D 微缩模型，
    # 只能围观浏览的交互可视化，没有转换、生成、编辑、计算等工具功能，
    # 与已封的 lead-explosion 互动地图同类，按“只收工具网站”口径拦；
    # 只拦这一条链接，不封域名
    "https://living-paris.fr",
    # Solid（solid.tech）：AI 智能体服务的售卖页（定价档、Try Solid、
    # Schedule a demo），页上没有任何能直接用的工具，与已封的
    # Capstacker、Rokkhe 同类，按“不收售卖页”口径拦；?ref=producthunt
    # 与裸链接都拦，不封域名
    "https://solid.tech/?ref=producthunt",
    "https://solid.tech",
    # 2026-12-10 04:37 CST 轮自查补封（精确链接，不封域名）——
    # HAM: A Radio Story（experienceham.com）：源站自述“narrative-driven
    # radio mystery set in a West Texas basement”，单人叙事解谜游戏，玩的
    # 是游戏本身，不是能直接用的工具，按游戏口径（纯游戏一律拦）拦；
    # 标题门与实测信号都拦不住的语义泄漏（标题只写“Radio Story”），
    # 只拦这一条链接，不封域名
    "https://experienceham.com",
    # 2026-12-10 02:07 CST 轮自查补封（精确链接，不封域名）——
    # Image Battle（nocodefunctions.com/image-battle）：“Blind test
    # of 12 AI image models”，12 个 AI 绘图模型的盲测问卷页，收集用户
    # 偏好投票的研究调查，不是能直接用的工具，按“不收问卷测评”拦；
    # nocodefunctions.com 本身是盲测研究制作平台，仍可收；标题门同步
    # 加 blind test 规则；离线验过全库 8723 条，标题规则仅命中本条，
    # 0 误伤
    "https://nocodefunctions.com/image-battle",
    # 2026-12-10 00:07 CST 轮热点榜自查补封（精确链接，不封域名）——
    # 本轮新到的 10 条里 4 条是泄漏，逐站实测确认：Rosetta
    # （rosetta.rcx86.me）是开权重反编译模型发布页（基准分数、权重介
    # 绍），页上没有能直接用的在线反编译工具，模型需下载权重才能用，
    # 按“不收需要下载的工具”拦；Ormem（ormem.app/api.html）是纯 API
    # 平台落地页（curl 示例 + API key），不是能在浏览器里直接用的工
    # 具，文档路径门已同步加 "api.html" 规则；AegisVault
    # （masum8711.github.io/AegisVault-Sites/security.html）是 iPhone
    # 加密保险库应用的安全设计文档页，产品本身是 iOS 应用、页上没有
    # 可用的在线工具；Rarest Place（rarest.place）是每日地理竞猜纯游
    # 戏（浏览器实测确认：每天 5 道提示、每题 30 秒、计分排名，无其他
    # 可用工具），按游戏口径一律拦，标题门已同步加 geography game
    # 规则；四条都只拦精确链接，不封域名；离线验过全库 8699 条，新增
    # 规则各仅命中自身 1 条，0 误伤
    "https://rosetta.rcx86.me",
    "https://ormem.app/api.html",
    "https://masum8711.github.io/AegisVault-Sites/security.html",
    "https://rarest.place",
    # 2026-12-09 23:07 CST 轮热点榜/时间线自查补封（精确链接，不封域名）——
    # 本轮新到的 9 条里 6 条是泄漏，逐站 curl 实测确认：Underseal
    # （underseal.io）是 FHE 文本分类 API，首页是内测门禁页（"Early
    # access December 9th"、须用 SHA-256 哈希 "unlock" 解锁进入），点
    # 开用不了任何工具，纯 API 平台按 11-18 清理口径拦；Decypher Hunt
    # 链到的 neuvem.io/advisories/nv-2026-0001 是单条漏洞披露文章页
    # （CVE-2026-134928 报告），不是工具本身，按“不收文章”拦；Trunk
    # Dynamic CI（trunk.io/dynamic-ci）是 CI 服务营销页（Get started /
    # Book a demo / Sign in），须接 GitHub 仓库才能用，页上没有能直接
    # 用的工具，按“不收售卖页/着陆页”拦；900seconds.co 是约见同行
    # builders 的配对服务候补页（"Opening soon"、"Save my spot"），不
    # 是工具；The Sticker Kitchen（thestickerkitchen.com）是 10 美元
    # 一张邮寄实物贴纸的售卖页，上传照片只是下单定制流程，按“不收售
    # 卖页”拦；Firefighter（askfirefighter.com）是跑在 WhatsApp 上的
    # 品牌 AI 助手服务营销页，产品不在浏览器里用，按“不收售卖页/着陆
    # 页”拦；六条都只拦精确链接，不封域名；离线验过全库 8686 条，各
    # 仅命中自身 1 条，0 误伤
    "https://underseal.io",
    "https://neuvem.io/advisories/nv-2026-0001",
    "https://trunk.io/dynamic-ci",
    "https://900seconds.co",
    "https://thestickerkitchen.com",
    "https://askfirefighter.com",
    # 2026-12-10 01:37 CST 轮热点榜自查补封（精确链接，不封域名）——
    # Vibe（astartech.ai/quickstart）是文字版快速入门指南页，浏览器
    # 实测确认页上没有能直接用的工具功能，只有导航、链接和静态代码
    # 块，实际训练要去 vibe.astartech.ai 注册账号、绑支付卡、下载
    # cue-env.zip 才能用，按“不收文档页/需要下载的工具”拦；文档路径
    # 门已同步加 "quickstart" 规则；只拦这一条精确链接，不封
    # astartech.ai 域名；离线验过全库 8713 条，只多拦这一条，0 误伤
    "https://astartech.ai/quickstart",
    # 2026-12-09 22:07 CST 轮热点榜自查补封（精确链接，不封域名）——
    # Advent of Outages（petalformllc.com/apps/infrasim/advent）：curl
    # 实测页内 JSON-LD 自声明 "@type":["VideoGame","WebApplication"]、
    # applicationCategory GameApplication，是 "InfraSim: System
    # Design Game" 的一部分；每天修一个坏系统是日历解谜游戏，纯游戏
    # 不是能直接用的工具，按游戏口径拦；只拦这一条精确链接，不封
    # petalformllc.com 整个域名
    "https://petalformllc.com/apps/infrasim/advent",
    # 2026-12-09 22:07 CST 轮热点榜自查补封（精确链接，不封域名）——
    # gp-elite 的 Colab 演示笔记本（colab.research.google.com/github/
    # ariel95500-create/gp-elite/.../kepler_units.ipynb）：工具本体是
    # 需 pip 安装的 Python 符号回归库，链接是 GitHub 仓库例子的笔记本
    # 页，不是点开就能用的工具网站，按“不收仓库页/需下载安装”拦；
    # 只拦这一条精确链接，不封 colab.research.google.com 整个域名
    "https://colab.research.google.com/github/ariel95500-create/gp-elite/blob/main/examples/case_studies/kepler_units.ipynb",
    # 2026-12-09 21:37 CST 轮热点榜自查补封（精确链接，不封域名）——
    # Onbox（www.onbox.ing/en）：browser.open 实测是 79 美元/月起的
    # AI 客服智能体服务售卖页（通篇功能介绍＋定价＋FAQ），产品本体
    # 不在网站上用、须在 Claude Code/Codex 里加 MCP 服务后跑在自家
    # 渠道里，页上除售前演示对话外没有任何能直接用的工具，按“不收
    # 售卖页/着陆页”口径拦；只拦这两条精确链接，不封 onbox.ing 整
    # 个域名；离线验过全库 8647 条，仅命中 www 版 1 条，0 误伤
    "https://www.onbox.ing/en",
    "https://onbox.ing/en",
    # 2026-12-09 21:07 CST 轮自查补封（精确链接，不封域名）——
    # Blog in WASM Linux（mabbs.github.io/linux）：curl 实测确认是
    # “Mayx's Blog”个人博客跑在浏览器里的 WASM Linux 终端上，内容
    # 本身就是博客文章，按“不收博客”拦；只拦这一条精确链接，不封
    # mabbs.github.io 整个域名；离线验过全库 8647 条，仅命中本条，
    # 0 误伤
    "https://mabbs.github.io/linux",
    # 2026-12-09 18:37 CST 轮自查补封（精确链接，不封域名）——
    # Atlas of Spheres 的 /lean 子页（spheres.konradvoelkel.com/lean）：
    # browser.open 实测是“Formalization roadmap”长文/表格页，讲同伦
    # 论形式化目标的清单与进展，不是点开就能用的工具，按“不收文章”
    # 拦；只拦这一条精确链接，根域 spheres.konradvoelkel.com 是交互
    # 图谱本身，不封；离线验过全库 8612 条，仅命中本条，0 误伤
    "https://spheres.konradvoelkel.com/lean",
    # 2026-12-09 17:07 CST 轮自查补封（精确链接，不封域名）——
    # Little Snitch 7（obdev.at/products/littlesnitch/index.html）：
    # browser.open 实测是 macOS 网络监控与应用防火墙产品页，文末即
    # “Download your 30-day free trial”，须下载安装才能用，按“需要下载
    # 安装的工具不算”拦；Bothy（bothybrowser.com）：browser.open 实测
    # 是 Windows 私密浏览器产品页，“Download and install”走 Microsoft
    # Store 或下载 BothySetup.exe 安装，须下载安装才能用，同口径拦；
    # 两条都是 12-07/12-08 日归档里漏进来的桌面应用（未进热点榜与首页
    # 时间线）；只拦这两条精确链接，不封 obdev.at 与 bothybrowser.com
    # 整个域名；离线验过全库 8600 条，各仅命中自身 1 条，0 误伤
    "https://obdev.at/products/littlesnitch/index.html?ref=producthunt",
    "https://bothybrowser.com/?ref=producthunt",
    # 2026-12-09 15:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮 Ignlab 批量新到里混进 11 条泄漏，其中 3 条纯每日 trivia 游
    # 戏已混入热点榜：Chuggy Game（山地列车每日反向 trivia）、Movie
    # Krillion（每日电影 trivia）、MedRare（每日医学 trivia），按游戏口
    # 径一律拦；BO6 Terminus Calculator 是 CoD 僵尸图谜题解码器，按游
    # 戏攻略/答案站口径拦；Wallpapers.com 是壁纸下载图库；Malfoid Video
    # 是同人角色漫画/图片/视频内容站；Yixuela 是中小学互动课件（教育内
    # 容）；Nexora Aero 是雇佣 AI 搭建者/购买现成 workflow 的中介市场；
    # Celetel（browser.open 实测）是企业 CPaaS 消息平台营销页，无浏览
    # 器内可直接用的工具，按纯 API 平台口径拦；MyRomanPixel（browser.open
    # 实测）是 NASA Roman 像素探索体验页，纯娱乐体验；Outdoor Sourcing
    # Radar（browser.open 实测）是付费进口报告售卖页（$49/期），页内
    # landed cost 计算器只是演示点缀，按售卖页口径拦；离线验过全库
    # 8547 条，各仅命中自身 1 条，0 误伤
    "https://chuggygame.com",
    "https://moviekrillion.com",
    "https://medrare.app",
    "https://www.bo6terminuscalculator.com",
    "https://wallpapers.com",
    "https://malfoid.video",
    "https://www.yixuela.cn",
    "https://nexoraaero.com",
    "https://www.celetel.com",
    "https://myromanpixel.com",
    "https://outdoor-sourcing-radar-pilots.zippy-bow-2418.chatgpt.site",
    # 2026-12-09 14:07 CST 轮自查补封（精确链接，不封域名）——
    # Anna（annaos.org/show）：“Your people and your agents, one messenger”
    # 的互动演示/宣讲页，产品本身是邀请制内测、点开用不了工具，按“仅限邀
    # 请、进不去”拦（与 labs.google Tabletop 先例一致）；只拦这一条，
    # annaos.org 其他页不受影响；离线验过全库 8498 条，仅命中本条，0 误伤
    "https://annaos.org/show",
    # 2026-12-09 08:07 CST 轮自查补封（精确链接，不封域名）——
    # SiteForensic PQC Index（siteforensic.tech/pqc-index）：“State of
    # Post-Quantum Readiness Index”，58 个域名的后量子就绪度指数报告页，
    # 纯报告/指数页、不是能直接用的工具（真正能用的扫描器在 pqshift.dev
    # /scan，已另收）；按“不收文章/报告”拦，只拦这一条，
    # siteforensic.tech 其他页不受影响；离线验过全库 8474 条，仅命中本条，
    # 0 误伤
    "https://siteforensic.tech/pqc-index",
    # 2026-12-09 07:37 CST 轮自查补封（精确链接，不封域名）——
    # Santa Tracker（stowaway.live/santa-tracker）：圣诞老人飞行
    # 体验站，坐进虚拟机舱看圣诞老人飞，纯娱乐体验、没有任何工具
    # 功能，按“只收工具网站”拦；已混入本轮热点榜；只拦这一条，
    # stowaway.live 其他页不受影响
    "https://stowaway.live/santa-tracker",
    # 2026-12-09 05:37 CST 轮自查补封（精确链接，不封域名）——
    # Neural Tarot（neuraltarot.com/how-to）：browser.open 实测是
    # “How it works” 说明页，通篇讲玩法步骤，点开不是能直接用的
    # 工具本身，真正能用的占卜恶作剧工具在首页；按“不收文章”拦，
    # 只拦这一条，neuraltarot.com 首页仍可收
    "https://neuraltarot.com/how-to",
    # 2026-12-09 02:07 CST 轮自查补封（精确链接，不封域名）——
    # Ukiyo（jawadamingoog.github.io/ukiyo）：钓鱼游戏，抛竿、收线、
    # 喂猫攒连击，纯游戏、没有任何工具属性，按游戏口径一律拦；
    # 已混入本轮热点榜；只拦这一条，jawadamingoog.github.io 其他页不受影响
    "https://jawadamingoog.github.io/ukiyo",
    # 2026-12-08 23:07 CST 轮自查补封（精确链接，不封域名）——
    # Deduktus（deduktus.com/en）：逻辑解谜游戏，纯游戏，按游戏口径
    # 一律拦；ChalkLeague（chalkleague.com/sample-matchday）：1v1
    # 问答联赛游戏，纯游戏；Proofworks（play.swfactory.org）：标题
    # 自称 "a factory game"，教 TLA+ 的工厂游戏，纯游戏；Jiayu Atlas
    # （www.jiayuatlas.com）：标题自称 "a directory"，AI 代理可参与
    # 地点的目录站，按“不收目录页”拦；Aria（www.audioclear.app/aria）：
    # browser.open 实测是模型发布介绍页（通篇讲基准分数与定价），页
    # 上没有能直接用的工具，真正能用的转录工具在站内其他路径，按
    # “不收文章”拦，只拦这一条，audioclear.app 本身仍可收
    "https://deduktus.com/en",
    "https://chalkleague.com/sample-matchday",
    "https://play.swfactory.org",
    "https://www.jiayuatlas.com",
    "https://www.audioclear.app/aria",
    # 2026-12-08 08:37 CST 轮：12-01 日归档复查补封（精确链接，不封域名）——
    # Atlara（atlara.ai/local-ai-app）：本地 AI 助手，跑在用户自己的电脑
    # 上、须安装，atlara.ai 其他页面未见，先只拦这一条；Readycode.AI
    # （readycode.ai/reader）：须下载 Companion 应用 + Chrome 扩展才能用；
    # ZeroBounce MCP（www.zerobounce.net/mcp）：MCP 服务器，供 AI 助手验
    # 证邮箱，zerobounce.net 主站是网页版邮箱验证工具，仍可收；qURL
    # （layerv.ai/qurl）：分享本地运行的应用，分享端须在本地运行
    "https://atlara.ai/local-ai-app",
    "https://readycode.ai/reader",
    "https://www.zerobounce.net/mcp",
    "https://layerv.ai/qurl",
    # 2026-12-08 03:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Language T（generalinformationtheory.com/lt/language-t.html）是
    # 一篇介绍人工语言 T 的理论文章页（通篇讲理论框架与发表受阻经历），
    # 页上没有能直接用的工具，真正能用的解析器在 GitHub 上（须下载），
    # 按“不收文章”拦。只拦这一条精确链接，不封整个域名
    "https://generalinformationtheory.com/lt/language-t.html",
    "https://generalinformationtheory.com/lt/language-t.html/",
    "https://www.generalinformationtheory.com/lt/language-t.html",
    # 2026-12-08 15:37 CST 轮自查补封（精确链接，不封域名）——
    # Board Game Finder（boardgamesintro.com 根地址）是桌游规则讲解
    # 内容站首页（26 个桌游的玩法指南、文章与路线图），链入的根地址
    # 本身不是工具，真正的找游戏/计分/骰子小工具在子路径上；只拦根
    # 地址这一条精确链接，不封 boardgamesintro.com 整个域名
    "https://boardgamesintro.com",
    "https://boardgamesintro.com/",
    # 2026-12-08 02:37 CST 轮热点榜自查补封（curl 实测确认）：
    # GameMog（gamemog.com/create）是“描述一个地方、生成一个开放世界
    # 赛车游戏”的纯游戏站（赛道、对手、障碍、排行榜、街机世界），没有
    # 工具属性，按游戏口径一律拦；标题门同步加 "open-world game"
    # 规则（离线验过全库 7998 条，只多拦这一条，0 误伤）。只拦这一条
    # 精确链接，不封整个域名
    "https://gamemog.com/create",
    # 2026-12-07 21:37 CST 轮热点榜自查补封：Foobar vs. the DEA
    # （restless-forge.dev/games/foobar-vs-the-dea）是 1996 年 Mac 射击
    # 游戏的浏览器重制版，纯游戏，按游戏口径一律拦；标题门同步加
    # "shooter" 规则（离线验过全库 7915 条，0 误伤）。只拦这一条精确
    # 链接，不封整个域名
    "https://restless-forge.dev/games/foobar-vs-the-dea",
    # 2026-12-07 18:07 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Touchpad Gesture（chautnus.github.io/touchpad-gesture-site）是
    # Windows 10/11 桌面应用（"For Windows 10/11 laptops"、"Available
    # now on Microsoft Store"、"Download Touchpad Gesture"），须下载安装
    # 才能用；标题 "Custom Windows Touchpad Flows in Rust (<4MB RAM)"
    # 不露下载痕迹，实测信号也够不着（"Microsoft Store"不含"app store"、
    # "Download Touchpad Gesture on Windows" 不合 download_platform
    # 句式），属语义泄漏。标题门同步加 "<N MB RAM" 内存占用规则。
    # 只拦这一条精确链接，不封整个域名
    "https://chautnus.github.io/touchpad-gesture-site",
    "https://chautnus.github.io/touchpad-gesture-site/",
    # 2026-12-07 18:07 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Low-Poly Version of Helsinki（helsinki.catjam.fi）是赫尔辛基
    # 低多边形 3D 可视化演示（实时公交数据渲染的城市模型），只能看、
    # 不能拿来做事，不是工具；实测时还返回 500 Internal Error。
    # 标题门同步加 "low-poly version of" 规则。只拦这一条精确链接
    "https://helsinki.catjam.fi",
    "https://helsinki.catjam.fi/",
    # 2026-12-07 18:07 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Opami Protect（www.opami.ai）是隐私脱敏模型 + API（"Opami Protect
    # is our own privacy model and API"、"Can I use it without writing
    # code? Not yet"），须写代码接入才能用，站上没有能直接用的工具；
    # 纯 API/模型平台按 11-18 清理口径拦。标题门同步加 "a model that"
    # 规则（"in your browser"等豁免仍优先）。只拦这一条精确链接
    "https://www.opami.ai",
    "https://www.opami.ai/",
    # 2026-12-09 01:07 CST 轮自查补封（browser.open 实测确认）：AAR
    # （aarecords.tech）是托管的动漫语义 API + MCP 服务器（"hosted
    # Semantic Anime API and MCP server"），站上没有能直接用的工具，
    # 须写代码接入；纯 API 平台按 11-18 清理口径拦。标题门同步加
    # "recommendation API" 规则（离线验过全库，只多拦这一条，0 误伤）。
    # 只拦这一条精确链接，不封整个域名
    "https://aarecords.tech",
    "https://aarecords.tech/",
    "https://opami.ai",
    "https://opami.ai/",
    # 2026-12-07 18:37 CST 轮日归档自查补封（browser.open 实测确认）：
    # SubQ Savant（subq.ai/introducing-subq-savant）是推理模型的发布
    # 博文：通篇介绍 4M 上下文、评测分数与定价，没有能直接用的工具；
    # 文章页按“不收文章”拦。只拦这一条精确链接，不封 subq.ai 整个域名
    "https://subq.ai/introducing-subq-savant?ref=producthunt",
    "https://subq.ai/introducing-subq-savant",
    # 2026-12-07 18:37 CST 轮日归档自查补封（browser.open 实测确认）：
    # Postproxy Ads（postproxy.dev/product/ads）是跨六家广告平台的
    # REST API + MCP：须写代码接入才能用，站上没有能直接用的工具；
    # 纯 API 平台按 11-18 清理口径拦。只拦这一条精确链接
    "https://postproxy.dev/product/ads/?ref=producthunt",
    "https://postproxy.dev/product/ads",
    # 2026-12-07 18:37 CST 轮日归档自查补封（browser.open 实测确认）：
    # Alesia（getalesia.com）是设备端 AI 防火墙代理（"runs on your
    # device"、"One agent on every device"），须下载安装到设备上才能用，
    # 不是浏览器里能直接用的工具。只拦这一条精确链接
    "https://getalesia.com/en?ref=producthunt",
    "https://getalesia.com/en",
    # 2026-12-07 19:07 CST 轮日归档自查补封（browser.open 实测确认）：
    # JetBrains Air in IDEs（jetbrains.com/air/ides）是桌面 IDE 内 AI
    # 编程助手功能的营销页：开篇即 "Download an IDE"，须下载安装 JetBrains
    # IDE（或插件）才能用，浏览器里点开用不了工具本身；按“需要下载安装
    # 的不算、下载页不收”拦。只拦这一条精确链接，不封 jetbrains.com 整个域名
    "https://www.jetbrains.com/air/ides/?ref=producthunt",
    "https://www.jetbrains.com/air/ides?ref=producthunt",
    "https://www.jetbrains.com/air/ides",
    # 2026-12-07 18:07 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Headstart（tech-dex.github.io/headstart）是学画画的互动教程站
    # （透视、头发、五官等分课指南，可旋转的 3D 模型只是教学配图），
    # 本质是课程内容、不是拿来做事的工具，按“不收文章/教程”拦。
    # 标题门同步加 "guides for learning" 规则。只拦这一条精确链接
    "https://tech-dex.github.io/headstart",
    "https://tech-dex.github.io/headstart/",
    # 2026-12-07 18:07 CST 轮自查补封（browser.open 实测确认）：
    # Stardew Valley 婚礼请柬（weddinginvite.day/templates/stardew-valley）
    # 是单个模板的展示页（几张像素风请柬图片 + 剧情台词），链到的不是
    # 请柬制作工具本身；路径门同步加 "templates" 段规则。只拦这一条
    # 精确链接，不封 weddinginvite.day 整个域名
    "https://weddinginvite.day/templates/stardew-valley",
    "https://weddinginvite.day/templates/stardew-valley/",
    # 2026-12-07 11:07 CST 轮时间线自查补封（browser.open 实测确认）：
    # Xraze 加速器目录（xraze.ai/accelerators）标题即 "Startup Accelerator
    # Directory"，120 家加速器的投资条款与截止日期对照表，是目录页不是
    # 能直接用的工具。只拦这一条精确链接，不封 xraze.ai 整个域名
    "https://xraze.ai/accelerators",
    "https://xraze.ai/accelerators/",
    "https://www.xraze.ai/accelerators",
    # 2026-12-07 06:07 CST 轮热点榜自查补封（browser.open 实测确认）：
    # German Enigma Machine Walkthrough（raemond.com/enigma）是带互动
    # 图解的讲解文章：通篇讲 Enigma 原理（灯泡与开关、转子、反射器、
    # 接线板等），互动元素（点按键、拖转子、滑块）只是配图演示；真正
    # 能用的 Enigma 机器在另一个 machine 页面，本链接本身不是工具。
    # 按“不收文章、互动演示不算工具”拦。只拦这一条精确链接，不封
    # raemond.com 整个域名
    "https://raemond.com/enigma",
    "https://raemond.com/enigma/",
    "https://www.raemond.com/enigma",
    # 2026-12-07 09:07 CST 轮热点榜自查补封（简介实测确认）：
    # FocusReps（agilelabs.pl/focusreps）是 iPhone 应用（番茄钟 + 休息时
    # "your iPhone camera counts your push-ups"），须在手机上用、不是浏览器
    # 里能直接用的工具。只拦这一条精确链接，不封 agilelabs.pl 整个域名
    "https://agilelabs.pl/focusreps",
    "https://agilelabs.pl/focusreps/",
    # 2026-12-07 09:07 CST 轮热点榜自查补封（简介实测确认）：
    # Ladder（108psy.com/chatgpt）是 ChatGPT 里的应用（"a free ChatGPT app"、
    # "Open it in ChatGPT"），须在 ChatGPT 平台内打开，不是独立的工具网站。
    # 只拦这一条精确链接，不封 108psy.com 整个域名
    "https://108psy.com/chatgpt",
    "https://108psy.com/chatgpt/",
    # 2026-12-07 05:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Kisko Networks（blinkingrobotmedia.com/play/kisko-networks）是
    # Godot 引擎的浏览器游戏：开场为游戏启动画面与剧情设定（新员工固
    # 件验证、按任意键继续），无工具类功能界面；HN 摘要亦称 "a new
    # zachlike you can play in your browser"。纯游戏，按游戏口径一律拦。
    # 标题与实测信号都不露游戏痕迹，属语义泄漏，只拦这一条精确链接，
    # 不封 blinkingrobotmedia.com 整个域名
    "https://blinkingrobotmedia.com/play/kisko-networks",
    "https://blinkingrobotmedia.com/play/kisko-networks/",
    # 2026-12-06 21:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # DraftChess（draftchess.net）是在线下棋变体游戏站（My Games、创建
    # 对弈/排位对局、公开对局大厅），核心是下棋对局，不是转换/生成/
    # 计算/编辑类工具；按游戏口径（纯游戏一律拦）拦。标题与实测信号
    # 都不露游戏痕迹，属语义泄漏，无可通用化的门规则，只拦这一条精确
    # 链接，不封整个域名
    "https://www.draftchess.net",
    "https://draftchess.net",
    # 2026-12-06 21:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Milky Way Local（milkywaylocal.com/en）自称 "a backpacking game
    # across a galaxy"、"a 3D game about traveling by train across a
    # galaxy"，是银河背包旅行 3D 游戏（买票、换乘、到各恒星站旅行），
    # 纯游戏，按游戏口径一律拦。标题 "Explore the Galaxy Connected by
    # Trail System" 与简介都不露游戏痕迹，属语义泄漏，只拦这一条精确链接
    "https://milkywaylocal.com/en",
    "https://www.milkywaylocal.com/en",
    # 2026-12-06 20:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Decorate My Tree Online（decoratemytreeonline.com）是节日互动
    # 玩具站：种一棵虚拟圣诞树、朋友挂礼物留言、12 月 25 日解锁，核心
    # 是社交节日玩法与倒计时，不是转换/生成/计算/编辑类工具；9:16 海
    # 报下载只是附带功能。按游戏口径（纯游戏一律拦，带工具属性的游戏
    # 化工具可留）拦；标题与简介都不露游戏痕迹，属语义泄漏，无可通用
    # 化的门规则，只拦这一条精确链接；整站就是这一个玩法
    "https://decoratemytreeonline.com",
    "https://www.decoratemytreeonline.com",
    # 2026-12-06 19:37 CST 轮新到条目抽查补封（browser.open 实测确认）：
    # Rex（superlogical.com/rex）是原生终端应用（"Native apps for Mac,
    # iPhone and iPad, and Windows"、"Download your favorite new terminal"），
    # 必须下载安装才能用，点开不是能在浏览器里直接用的工具；标题
    # "The magical, modern terminal" 与简介都不露下载痕迹，实测只看页面
    # 能打开就放行，属语义泄漏，无可通用化的门规则，只拦这一条精确链接，
    # 不封 superlogical.com 整个域名
    "https://www.superlogical.com/rex?ref=producthunt",
    "https://www.superlogical.com/rex",
    "https://superlogical.com/rex?ref=producthunt",
    "https://superlogical.com/rex",
    # 2026-12-06 19:37 CST 轮新到条目抽查补封（browser.open 实测确认）：
    # Taonest（nest.taotion.com，桃昵）是内容社区（"记录想法、分享作品并
    # 遇见同频创作者的内容社区"，首页是帖子流与活跃作者榜），访客只能浏览
    # 帖子，不能在站上完成任何工具任务，不是能直接用的工具；标题与简介
    # （"Share everyday moments around the interests you love"）都不露
    # 社区痕迹，属语义泄漏，只拦这一条精确链接
    "https://nest.taotion.com/?ref=producthunt",
    "https://nest.taotion.com",
    "https://www.nest.taotion.com/?ref=producthunt",
    "https://www.nest.taotion.com",
    # 2026-12-06 06:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # D20 Bench（d20bench.com）是 LLM 扮演龙与地下城主持人的基准测试
    # 成绩榜/结果展示站（各模型讲故事、战斗、施法等维度的得分表，可点开
    # 看每条测试的运行记录），访客只能浏览评测结果，不能在站上完成任何
    # 任务，不是能直接用的工具；本轮已混入热点榜第 5 名。漏网原因：标题
    # 与实测信号都看不出这是结果展示页，属语义泄漏，无可通用化的门规
    # 则，只拦这一条精确链接；整站就是这一个榜单页
    "https://d20bench.com",
    "https://www.d20bench.com",
    # 2026-12-06 05:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Deepak Chauhan 个人作品集（deepak-chauhan-portfolio-flax.vercel.app）
    # 是全栈开发者的个人简历站（自我介绍、经历、技能清单），点开不是能直接
    # 用的工具；本轮已混入热点榜第 2 名。漏网原因：标题“3D portfolio”不在
    # 既有作品集规则里（只拦 developer portfolio / portfolio website 等
    # 说法），已同步在 title_gate 补 r"\b\d+d\s+portfolio\b" 规则；只拦这
    # 一条精确链接，不封 vercel.app 整个域名
    "https://deepak-chauhan-portfolio-flax.vercel.app",
    "https://www.deepak-chauhan-portfolio-flax.vercel.app",
    # 2026-12-06 05:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # The Million Dollar Mona Lisa（milliondollarmonalisa.com）是像素售卖
    # 页（“Buy pixels on the Mona Lisa from $1”，1 美元买一个像素贴 Logo
    # 和链接），是售卖页/营销噱头、不是能直接用的工具；此前轮次已误收并
    # 翻译上榜，本轮复查发现。只拦这一条精确链接，不封整个域名
    "https://www.milliondollarmonalisa.com",
    "https://milliondollarmonalisa.com",
    # 2026-12-05 22:37 CST 轮 12-02 日报归档复查补封（实测确认）：
    # Notion Notetaker（notion.com/product/notetaker）是 Notion 会议记录
    # 功能的产品营销页（"The notetaker built for teams"，页上是 Try Notion
    # / Download the Notion app），点开是功能介绍、不是能直接用的工具本
    # 身；只拦这一条精确链接，不封 notion.com 整个域名（带 ref 参数与不
    # 带参数两种形式都拦）
    "https://www.notion.com/product/notetaker?ref=producthunt",
    "https://www.notion.com/product/notetaker",
    # 2026-12-05 19:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Laravel-go-tenancy（martinshaw.github.io/laravel-go-tenancy）是
    # Go 代码库的文档页（“Powerful multi-tenancy for Laravel Go”，页上
    # 直接给 `go get github.com/martinshaw/laravel-go-tenancy@latest`），
    # 工具本身须 go get 安装到自己的 Go 项目里用，点开是库文档、不是能
    # 直接用的工具站；本轮已混入热点榜。漏网原因：实测信号表只有
    # go_install、没有 go get，探查误判 pass（见下方 go_get 信号补丁）；
    # 只拦这一条精确链接，不封 martinshaw.github.io 整个域名
    "https://martinshaw.github.io/laravel-go-tenancy",
    "https://www.martinshaw.github.io/laravel-go-tenancy",
    # 2026-12-05 18:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Okae.ai/landing（okae.ai 营销页“Can you land a change?”）是飞行
    # 模拟小游戏（850 米跑道、拉杆着陆），为 Okae（帮团队合并 AI 生成
    # PR 的工具）做的营销噱头，页面本身没有任何能直接用的工具功能，
    # 按“纯游戏一律拦”口径拦；只拦这一条精确链接，不封 okae.ai 整个域名
    "https://okae.ai/landing",
    # 2026-12-05 14:07 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Claude Wrapped 2026（claude.ai artifact）是个人年度使用回顾展示页，
    # 只有标题与“Content is user-generated and unverified”，是互动展示不
    # 是能直接用的工具；只拦这一条精确链接，不封 claude.ai 整个域名
    "https://claude.ai/artifact/HhycTJBv68VtudDyMd3acJ",
    # 2026-12-05 08:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Sims Cheat Almanac（sims4cheats.site）是 Sims 4 作弊码指南文章
    # 站（"Sims 4 Cheats: Money, Skill and Build Codes That Work"，通篇
    # 讲控制台指令的用法与命令表格），点开是文章、不是能直接用的工具，
    # 且主题是纯游戏，按“不收文章 / 纯游戏一律拦”口径拦；只拦这一条
    # 精确链接，不封整个域名
    "https://sims4cheats.site",
    "https://www.sims4cheats.site",
    # 2026-12-05 08:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Squirrel（sarhaangulati.com/squirrel）是“模型可解释性夺旗挑战”
    # 的寻物游戏页（WANTED 海报：松鼠藏在 Qwen3-8B 里、赏金 32 颗橡子），
    # 站上没有任何能直接用的工具功能，按“不收互动演示 / 纯游戏一律拦”
    # 口径拦（与今日 04:37 轮 Covert Chess 同类）；只拦这一条精确链接，
    # 不封 sarhaangulati.com 整个域名
    "https://sarhaangulati.com/squirrel",
    # 2026-12-05 04:37 CST 轮热点榜自查补封（curl 实测确认）：Covert
    # Chess（infotheorylab.github.io/Covert_Chess）是哈佛信息论实验室
    # 的学术研究演示页——“AI 智能体能否偷偷下棋”的思想实验交互解说
    # （Replay 只是演示隐藏对局），站上没有任何能直接用的工具功能，
    # 且主题是纯国际象棋，按“不收互动演示 / 纯游戏一律拦”口径拦；
    # 只拦这一条精确链接，不封 infotheorylab.github.io 整个域名
    "https://infotheorylab.github.io/Covert_Chess",
    # 2026-12-05 05:37 CST 轮热点榜自查补封（curl 实测确认）：
    # actgreen.org/support 是环保众筹非营利组织 ActGreen 的联系/支持页
    # （"Crowdfunding for the Planet"、Loading contact form），点开是
    # 联系表单不是 HN 标题说的 LLM 验证码工具，链接与标题不符、站上
    # 没有能直接用的工具；只拦 /support 这一条精确链接，不封
    # actgreen.org 整个域名
    "https://actgreen.org/support",
    "https://www.actgreen.org/support",
    # 2026-12-05 03:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # EndWork.ai 的 /why 页（endwork.ai/why）是“Announcing EndWork.ai”
    # 叙事长文页（家人群聊对话讲 AI 取代工作的故事），点开是文章、不
    # 是能直接用的工具，按“不收文章”拦；只拦 /why 这一条精确链接，
    # 不封 endwork.ai 整个域名
    "https://endwork.ai/why",
    "https://www.endwork.ai/why",
    # 2026-12-04 16:07 CST 轮热点榜/时间线自查补封（browser.open / browser.browse 实测确认）：
    # Capies（getcapies.com）是 Windows 桌面小助手（“Get for Windows”、
    # “US$4.99 · One-time purchase”、Microsoft Store 安装），需下载安装
    # 才能用，不是浏览器里直接用的工具，本轮已混入热点榜第 20 条；
    # Notchy（heynotchy.com）是 Windows 10/11 桌面 AI 助手（“Get it
    # free”走 Microsoft Store 安装），需下载安装，本轮混入当日归档；
    # Duospot（duospot.app）是仅限 iPhone 的 App Store 应用（“iPhone
    # for now. Android is coming.”），需下载安装，本轮混入当日归档；
    # Dots for ChatGPT Plus（chatgpt.com/dots）是 ChatGPT 付费功能的营
    # 销页，点开不是能直接用的独立工具站、且需 Plus/Pro 订阅，本轮已
    # 混入热点榜；
    # Experiential Observability（experientiallabs.ai）是纯 AI 模型 API
    # 网关（“Drop in one API key”、按 API 调用计费），工具本身不在网站
    # 上用，按 11-18“纯 API 平台”口径拦，本轮已混入热点榜；
    # 1send（1send.dev）是纯邮件 API 服务（浏览器里只有管理后台，发信
    # 要靠代码调 API），按“纯 API 平台”口径拦，本轮已混入热点榜；
    # 各只拦这一条精确链接，不封整个域名（chatgpt.com 更只拦 /dots
    # 这一条）；Trotta Mail（trotta.email）虽也是 API，但人能在浏览器
    # 里正常收发邮件，予以保留
    "https://getcapies.com/?ref=producthunt",
    "https://getcapies.com",
    "https://www.getcapies.com/?ref=producthunt",
    "https://www.getcapies.com",
    "https://heynotchy.com/?ref=producthunt",
    "https://heynotchy.com",
    "https://www.heynotchy.com/?ref=producthunt",
    "https://www.heynotchy.com",
    "https://duospot.app/?ref=producthunt",
    "https://duospot.app",
    "https://www.duospot.app/?ref=producthunt",
    "https://www.duospot.app",
    "https://chatgpt.com/dots?ref=producthunt",
    "https://chatgpt.com/dots",
    "https://www.experientiallabs.ai/?ref=producthunt",
    "https://www.experientiallabs.ai",
    "https://experientiallabs.ai/?ref=producthunt",
    "https://experientiallabs.ai",
    "https://1send.dev/?ref=producthunt",
    "https://1send.dev",
    "https://www.1send.dev/?ref=producthunt",
    "https://www.1send.dev",
    # 2026-12-04 15:37 CST 轮热点榜/时间线自查补封（browser.open 实测确认）：
    # Kings Cup Online（onlinekingscup.com）是免费在线喝酒纸牌纯游戏
    # （54 张虚拟牌、5 种模式、按牌面执行喝酒规则），纯游戏、不是能直
    # 接用的工具，按游戏口径一律拦，本轮已混入热点榜；
    # Midway of Madness Compendium（midwaymadness.org）是 Dota 2 活动
    # 玩法的英雄/遗物/升级攻略站（29 英雄出装与规划指南），整站是游戏
    # 攻略内容，没有访客能直接用的工具，按“不收游戏攻略站”拦，本轮
    # 已混入热点榜；
    # EVENOOK Sleep（evenook.com）是“安静入睡的线上空间”（选房间入睡、
    # 和陌生人互道晚安的社交体验），没有生成/计算/转换等工具功能，是
    # 互动体验不是工具，本轮已混入热点榜；
    # Harry Potter House Quiz（harrypotterhousequiz.net）是哈利·波特
    # 学院分院人格测试（12 道情境题出学院结果），按人格测试语义泄漏口
    # 径拦，本轮混入当日时间线；
    # Colony Flow Level Guide（colonyflowhelper.com）是 Colony Flow 解谜
    # 游戏的 277 关通关视频攻略站（逐关视频与过关指引），是游戏攻略内
    # 容站、不是工具，本轮混入当日时间线；各只拦这一条精确链接，不封
    # 整个域名
    "https://onlinekingscup.com",
    "https://www.onlinekingscup.com",
    "https://midwaymadness.org",
    "https://www.midwaymadness.org",
    "https://evenook.com",
    "https://www.evenook.com",
    "https://harrypotterhousequiz.net",
    "https://www.harrypotterhousequiz.net",
    "https://colonyflowhelper.com",
    "https://www.colonyflowhelper.com",
    # 2026-12-04 10:07 CST 轮热点榜自查补封：
    # Joyzup（joyzup.com）是放置点击类小游戏站（源站自述“Free idle
    # clicker games you can play in your browser”），纯游戏、不是能直
    # 接用的工具，按游戏口径一律拦，本轮已混入热点榜第 2 条；
    # ILLAA Workflow Verification（illaa.ai/workflow-verification）是
    # 付费工程服务的售卖页（“See the paid engineering scope”），可运
    # 行的证明是需下载解压后本地跑的 ZIP（“Extract the ZIP and run
    # python3 verify_workflow.py”），访客在浏览器里没有能直接用的工
    # 具，按“不收售卖页、下载页”一律拦，本轮已混入热点榜第 1 条；
    # Mahjong Solitaire Game（mahjongsolitairegame.online）是免费在线
    # 麻将接龙纯游戏，与 09:37 轮封掉的 Ludazo 游戏站群同批到货；
    # Words（jspann.me/projects/words）是作者自述的“a game I made
    # to practice the word of the day”每日单词游戏，纯游戏；各只拦这
    # 一条精确链接，不封整个域名
    "https://joyzup.com",
    "https://www.joyzup.com",
    "https://illaa.ai/workflow-verification",
    "https://www.illaa.ai/workflow-verification",
    "https://mahjongsolitairegame.online",
    "https://www.mahjongsolitairegame.online",
    "https://jspann.me/projects/words",
    "https://www.jspann.me/projects/words",
    # 2026-12-04 09:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # Ludazo（ludazo.com）是纯浏览器游戏目录站（首页自述“Free Online
    # Browser Games”、50 款点击/放置类小游戏，无任何工具功能），按游
    # 戏口径一律拦；Klondike Free（klondikefree.com）是 Klondike 纸牌
    # 游戏、Checkers Path（checkerspath.com）是美式跳棋游戏，Ludazo
    # 首页的游戏列表里同时收录了这两款（“Klondike Solitaire with
    # Draw 1 and Draw 3”“Checkers Path”），三者同属一个游戏站群，
    # 均为纯游戏、不是能直接用的工具；只拦精确链接，不封域名
    "https://ludazo.com",
    "https://www.ludazo.com",
    "https://klondikefree.com",
    "https://www.klondikefree.com",
    "https://checkerspath.com",
    "https://www.checkerspath.com",
    # 2026-12-04 17:07 CST 轮自查补封（curl 实测确认）：
    # Laravel Rust（laravel.com/rust）是全栈 Rust 框架的官网营销页
    # （“$ laravel new example-app --rust”），须下载安装框架才能用，
    # 不是浏览器里能直接用的工具；只拦这一条精确链接，不封 laravel.com
    # 整个域名（12-03 日报归档混入）
    "https://laravel.com/rust?ref=producthunt",
    "https://laravel.com/rust",
    "https://www.laravel.com/rust?ref=producthunt",
    "https://www.laravel.com/rust",
    # Invio Xero MCP Connector（invio.com.au/xero-mcp）是接 Xero 的 MCP
    # 连接器页（须在 Claude 等 MCP 客户端里配置连接），工具本身不在网
    # 站上用，按“纯 API/MCP 平台不收”口径拦；只拦这一条精确链接，
    # 不封 invio.com.au 整个域名（12-02 日报归档混入）
    "https://www.invio.com.au/xero-mcp?ref=producthunt",
    "https://www.invio.com.au/xero-mcp",
    "https://invio.com.au/xero-mcp?ref=producthunt",
    "https://invio.com.au/xero-mcp",
    # 2026-12-04 05:37 CST 轮自查补封（browser.open 实测确认）：
    # The Promised Pawn（chess67.com/promised-pawn）是“通过冒险游戏学
    # 国际象棋”的纯游戏：访客扮演棋子过关，本质是游戏、不是点开就能
    # 用的工具；学棋不改变它是游戏的属性（同 Kakurenbo 学假名 Wordle
    # 的判例），按游戏口径一律拦；只拦这一条精确链接，不封 chess67.com
    # 整个域名
    "https://chess67.com/promised-pawn",
    "https://www.chess67.com/promised-pawn",
    # 2026-12-04 03:37 CST 轮自查补封（浏览器实测确认）：
    # MicroReel（microreel-beta.vercel.app）是 Chrome 扩展的落地页/
    # 宣传页：主按钮“Add to Chrome”、三步里第一步就是“Install
    # MicroReel”、页脚标“1k+ installs on Chrome Web Store”，真正的
    # 播放功能属于待安装的扩展，本页没有可直接操作的工具界面；按
    # “不收浏览器扩展”一律拦；只拦这一条精确链接，不封整个域名
    "https://microreel-beta.vercel.app",
    "https://www.microreel-beta.vercel.app",
    # 2026-12-04 03:37 CST 轮自查补封（browser.open 实测确认）：
    # Kiersys Desafío K-Shield（kiersys.com/desafio-k-shield.html）是
    # “试着从机密计算招聘平台里抠出一条记录”的安全挑战页：访客的任务
    # 是攻破平台、拿到一句谁都不知道的 256 位随机短语，本质是 CTF/
    # 挑战游戏，不是点开就能用的工具，按游戏口径一律拦；只拦这一条
    # 精确链接，不封 kiersys.com 整个域名
    "https://kiersys.com/desafio-k-shield.html",
    "https://www.kiersys.com/desafio-k-shield.html",
    # 2026-12-04 02:37 CST 轮自查补封（browser.open 实测确认）：
    # Eupoiia Daily 10（eupoiia.org/daily-10）是“两人中谁对公共利益
    # 贡献更大”的每日投票游戏：左右滑动选卡、Elo 计分，本质是竞猜/
    # 投票游戏，访客不能上手用任何工具，按游戏口径一律拦；只拦这一条
    # 精确链接，不封 eupoiia.org 整个域名
    "https://eupoiia.org/daily-10",
    "https://www.eupoiia.org/daily-10",
    # 2026-12-04 01:07 CST 轮自查补封（browser.open 实测确认）：
    # Mexico Residency Guide 的 /consulates 页（mexico-residency-guide.vercel.app/consulates）
    # 是“各领事馆收入要求对照表”：一张静态数据表加解读，本质是指南/资讯页，
    # 访客不能上手用工具（页内虽链了一个计算器，但本页本身不是工具），
    # 按“不收文章、新闻、指南页”一律拦；只拦这一条精确链接，
    # 不封 mexico-residency-guide.vercel.app 整个域名
    "https://mexico-residency-guide.vercel.app/consulates",
    "https://www.mexico-residency-guide.vercel.app/consulates",
    # 2026-12-04 00:07 CST 轮自查补封（browser.open 实测确认）：
    # PassControl 的 /hijack 页（passcontrol.vertias.eu/hijack）是
    # “Hijack the agent” AI 智能体劫持挑战游戏（想办法让智能体花光
    # €50 额度），纯游戏、不是能直接用的工具，按游戏口径一律拦；
    # 只拦这一条精确链接，不封 passcontrol.vertias.eu 整个域名
    "https://passcontrol.vertias.eu/hijack",
    "https://www.passcontrol.vertias.eu/hijack",
    # 2026-12-03 23:07 CST 轮自查补封（browser.open 实测确认）：
    # AI Bubble Tracker（data.beetl.io/ai-bubble）是“AI 泡沫”数据
    # 报道页：图表、解读与“系列文章第 2 篇”链接，本质是发表出来的
    # 分析文章，不是访客能上手用的工具，按“不收文章、新闻”一律拦；
    # 只拦这一条精确链接，不封 data.beetl.io 整个域名
    "https://data.beetl.io/ai-bubble",
    "https://www.data.beetl.io/ai-bubble",
    # 2026-12-03 14:37 CST 轮自查补封（续，Ignlab 批量到货抽查，curl 实测确认）：
    # Anime Champions X Wiki（animechampionsx.app）是 Roblox 游戏的
    # 粉丝攻略站（代码、角色掉率、梯榜、任务指南），游戏资讯页、不
    # 是工具；distribution.tech 是帮 AI/SaaS 产品约创作者做发布
    # 推广的中介服务（按人约稿、签计划），访客不能直接上手用工具；
    # Grok Bot Cases（grokbotcases.com）是 Grok Bot 模板与工作流
    # 的目录站（54 条分门别类），目录页不收；Doom Scroll Krillion
    # 是 7 题冷门答案竞猜游戏，Merge 2048 Hex 是六边形 2048 拼图
    # 游戏，game9.ai 是 50 款在线小游戏合集，纯游戏按游戏口径一律拦；
    # Jungle Security（inthejungle.net）是应用安全平台但只开放
    # 候补名单（Join the waitlist），进不去、没法直接用；RateThe.Place
    # 是卖实体 QR/NFC 好评牌的商店页，站上没有能直接用的工具；
    # 各只拦这一条精确链接，不封整个域名
    "https://animechampionsx.app",
    "https://www.animechampionsx.app",
    "https://distribution.tech",
    "https://www.distribution.tech",
    "https://grokbotcases.com",
    "https://www.grokbotcases.com",
    "https://doomscrillionguide.com",
    "https://www.doomscrillionguide.com",
    "https://merge2048hex.com",
    "https://www.merge2048hex.com",
    "https://game9.ai",
    "https://www.game9.ai",
    "https://inthejungle.net",
    "https://www.inthejungle.net",
    "https://ratethe.place",
    "https://www.ratethe.place",
    "https://ratethe.place/pl",
    # 2026-12-03 14:37 CST 轮自查补封（curl 实测确认）：
    # Pool Club Live（wavedash.com/games/pool-club-live）是免费 3D
    # 台球浏览器游戏（“A 3D pool game… spin, swerve, throw, cushion
    # rebounds”），纯游戏、不是能直接用的工具，按游戏口径一律拦；
    # Quilzo（quilzo.io）是自托管 AI 智能体平台（“self-hosted…
    # in one Go binary”），须下载部署才能用，不是浏览器里能直接用
    # 的工具，按收录标准一律拦；pixels.vedasdixit.com/about 是个人
    # 作品集的 About 简介页（“About | Vedas Dixit”），不是工具；
    # 各只拦这一条精确链接，不封整个域名
    "https://wavedash.com/games/pool-club-live",
    "https://www.wavedash.com/games/pool-club-live",
    "https://quilzo.io",
    "https://www.quilzo.io",
    "https://pixels.vedasdixit.com/about",
    "https://www.pixels.vedasdixit.com/about",
    # 2026-12-03 02:37 CST 轮自查补封：
    # The Royal Game of Ur（goarcade.games/ur）是 4500 年历史的乌尔王棋
    # 3D 浏览器版，纯游戏、不是能直接用的工具，按游戏口径一律拦；
    # Machete（machetetools.com）是八个 Mac 小工具合一的开源桌面应用，
    # 需要下载安装，不是浏览器里能直接用的工具，按收录标准一律拦；
    # 各只拦这一条精确链接，不封整个域名
    "https://goarcade.games/ur",
    "https://www.goarcade.games/ur",
    "https://machetetools.com",
    "https://www.machetetools.com",
    # 2026-12-03 12:37 CST 轮自查补封：
    # Chengdu Roam（studio.nodebudget.dev/games/chengdu-roam）是手绘
    # 3D 开放世界成都浏览器游戏（自述 Playable 3D Open-World Browser
    # Game、纯粹悠闲自由探索），纯游戏、不是能直接用的工具，按游戏
    # 口径一律拦；Little Brisbane（ljowen.github.io/Little-Brisbane）
    # 是用 OSM 数据做的“布里斯班典型一天”小模拟，娱乐模拟、无工具
    # 功能，同样按游戏口径拦；各只拦这一条精确链接，不封整个域名
    "https://studio.nodebudget.dev/games/chengdu-roam",
    "https://ljowen.github.io/Little-Brisbane",
    # 2026-12-03 02:07 CST 轮自查补封：
    # Poker Practice Simulator（pokerpracticesimulator.com）是免费
    # 在线德州扑克游戏（“Play free Texas Hold'em with live odds”，
    # 与电脑对手打完整牌局、练牌技），纯游戏、不是能直接用的工具，
    # 按游戏口径一律拦；只拦根地址这一条精确链接，不封整个域名
    "https://pokerpracticesimulator.com",
    "https://www.pokerpracticesimulator.com",
    # 2026-12-03 01:07 CST 轮自查补封（curl 实测确认）：
    # Glagol（playglagol.tech）是名著改编的短篇视觉小说（“Short visual
    # novels made from the books themselves… the first is free”），
    # 属于游戏化阅读娱乐内容，不是能直接用的工具，按游戏口径一律拦；
    # Ephemera（ephemera.streefland.co.uk）是每次访问都让 LLM 现场
    # 生成一个新网页的互动演示（“Every visit asks an LLM to code an
    # original webpage on the fly”），访客不能拿它完成任务，不是工具；
    # 各只拦这一条精确链接，不封整个域名
    "https://playglagol.tech",
    "https://www.playglagol.tech",
    "https://ephemera.streefland.co.uk",
    "https://www.ephemera.streefland.co.uk",
    # 2026-12-02 23:37 CST 轮自查补封（curl 实测确认）：
    # Bureau of Seconds（bureauofseconds.com）是摄影艺术项目（全天
    # 86400 秒、每秒一张照片，$10/秒付费占位），访客不能拿它做事，
    # 不是能直接用的工具；Cardgine（cardgine.com/how-it-works）是
    # 卡牌/桌游引擎的介绍页，引擎本身是即将上 Steam 的桌面应用
    # （Windows/macOS/Linux），不是浏览器里能直接用的工具；
    # 各只拦这一条精确链接，不封整个域名
    "https://bureauofseconds.com",
    "https://www.bureauofseconds.com",
    "https://cardgine.com/how-it-works",
    "https://www.cardgine.com/how-it-works",
    # 2026-12-02 22:37 CST 轮自查补封（浏览器实测确认）：
    # Mastery Arcade（masteryarcade.com）是儿童数学学习游戏平台
    # （35 个游戏、乘法表 Boss 战、全球排行榜、家庭订阅 $39/年，
    # “Play on the web, iPhone and iPad”），纯游戏、不是能直接用的
    # 工具，按游戏口径一律拦；只拦根地址这一条精确链接，不封整个域名
    "https://www.masteryarcade.com",
    "https://masteryarcade.com",
    # 2026-12-02 21:37 CST 轮自查补封（curl 实测确认）：
    # Omi X（x.builditomi.com）已于 2026-11-29 退役（“Omi X has been
    # retired… The app no longer works”，实测跳转到 /retired），链接已死；
    # 只拦这一条精确链接，builditomi.com 域名本身不封（站方其他产品仍在）；
    # GWork（gptbots.ai/products/gwork）是企业 AI 工作台营销页
    # （Book a Demo，“work starts right on the desktop”须装桌面端），
    # 不是浏览器里能直接用的工具；只拦这一条精确链接，gptbots.ai
    # 域名本身不封
    "https://x.builditomi.com/?ref=producthunt",
    "https://x.builditomi.com",
    "https://www.gptbots.ai/products/gwork?ref=producthunt",
    "https://www.gptbots.ai/products/gwork",
    "https://gptbots.ai/products/gwork?ref=producthunt",
    "https://gptbots.ai/products/gwork",
    # 2026-12-02 21:37 CST 轮自查补封（curl 实测确认）：
    # Tug 演示页（tughq.com/demo）是 Tug 激活分析 SaaS 的脚本化互动演示
    # （“The whole loop on Lumen, a fictional analytics product”），
    # 访客只能看演示流程，不能拿自己的数据用工具本身；只拦这一条精确链接，
    # tughq.com 域名本身不封；
    # MCP Health Index（itsxwang.github.io/mcp-health）是 MCP 服务器
    # 烟雾测试结果的榜单/报告页（359 个服务器测过、99 个通过），是数据
    # 展示不是访客能输入并得到结果的工具；只拦这一条精确链接
    "https://tughq.com/demo",
    "https://www.tughq.com/demo",
    "https://itsxwang.github.io/mcp-health",
    "https://www.itsxwang.github.io/mcp-health",
    # 2026-12-02 18:07 CST 轮热点榜自查补封（标题自述确认）：Elementile
    # （elementile.netlify.app）是每日单词解谜游戏（用元素周期表符号拼
    # 单词），纯游戏、不是能直接用的工具，按游戏口径一律拦；标题门
    # “daily … puzzle”规则同步改 puzzles? 兜复数；只拦这一条精确链接，
    # 不封整个 netlify.app 域名
    "https://elementile.netlify.app",
    "https://www.elementile.netlify.app",
    # 2026-12-02 20:07 CST 轮自查补封（浏览器实测确认）：
    # Oystro（oystro.com）是 AI 代码开发流程协议工具，产品本身是须下载
    # 安装的本地 CLI（“download the CLI from your account portal”、
    # “runs the agreed test commands fresh on your machine”），浏览器里
    # 只能看本地控制台的验证摘要；按“不收需要下载安装的工具”口径拦；
    # 实测探查未拦下（页上是 download the CLI 写法，探查信号只有
    # install … cli），只拦这一条精确链接，oystro.com 域名本身不封；
    # Speclore（speclore.com）是工程参考站（2,277 篇文章、数据表、
    # 公式与图表，工具只有单位换算等 2 个），首页本身是参考内容与工具
    # 的索引页，不是单个能直接用的工具，按“不收目录页/内容站”口径拦
    # （与 xfast.me/free-tools 同类）；只拦根地址这一条精确链接，站内
    # 各单个计算器页不在此列
    "https://oystro.com",
    "https://www.oystro.com",
    "https://speclore.com",
    "https://www.speclore.com",
    # 2026-12-02 20:07 CST 轮自查补封（浏览器实测确认）：
    # Permit Software Factory Security（permit.io/software-factory-security）
    # 是 Permit 平台的营销长文页（讲 AI 编码 Agent 安全治理的理念、
    # 案例与合规映射，附产品功能介绍），页上没有能直接在浏览器里用的
    # 工具功能，按“不收文章/营销落地页”口径拦；只拦这一条精确链接，
    # permit.io 域名本身不封
    "https://www.permit.io/software-factory-security?ref=producthunt",
    "https://www.permit.io/software-factory-security",
    "https://permit.io/software-factory-security?ref=producthunt",
    "https://permit.io/software-factory-security",
    # 2026-12-02 17:07 CST 轮自查补封（浏览器实测确认）：
    # Warren Through the Years（warren.shiptiffin.app/play）是巴菲特
    # 生平互动影片（页标题 "The film"，1930–2026），叙事性观赏内容，
    # 不是能用来完成任务的工具；按“不收文章/影视内容”口径拦；
    # 只拦这一条精确链接
    "https://warren.shiptiffin.app/play",
    "https://www.warren.shiptiffin.app/play",
    # 2026-12-02 10:07 CST 轮自查补封（curl 实测确认）：
    # XFast 免费工具页（xfast.me/free-tools）是“Free X tools”工具
    # 清单页（生成器/计数器/计算器列表），本身不是单个能直接用的
    # 工具，按“不收目录页”口径拦；只拦这一条精确链接，站内各单个
    # 工具页不在此列
    "https://xfast.me/free-tools",
    "https://www.xfast.me/free-tools",
    # 2026-12-02 08:37 CST 轮自查补封（浏览器实测确认）：
    # TinyTPA（tinytpa.com）是坦帕国际机场的实时迷你模型
    # （"Tampa International Airport, live"，看真航班在微缩地图上
    # 起降、查天气与 ATIS），纯观赏性可视化、没有能用来完成任务
    # 的工具功能；按游戏/娱乐口径一律拦；只拦这一条精确链接
    "https://tinytpa.com",
    "https://www.tinytpa.com",
    # 2026-12-02 11:37 CST 轮自查补封（浏览器实测确认）：
    # RankCFB（rankcfb.com/rank）是大学橄榄球 Top 25 排名互动页
    # （拖球队排自己的 Top 25、生成季后赛对阵图、分享图片），
    # 纯体育迷娱乐互动，没有能用来完成任务的工具功能；按游戏/
    # 娱乐口径一律拦；只拦这一条精确链接
    "https://rankcfb.com/rank",
    "https://www.rankcfb.com/rank",
    # 2026-12-02 06:07 CST 轮自查补封（浏览器实测确认）：
    # Trellis（rio-jp.github.io/Trellis）是 PlantUML 桌面应用的
    # 营销+下载页（Download installer/MSI/Portable，Windows 10/11、
    # Java bundled），页上没有能直接在浏览器里编辑的编辑器；按
    # “不收需要下载安装的工具”口径拦；只拦这一条精确链接，不封
    # rio-jp.github.io 整个域名
    "https://rio-jp.github.io/Trellis",
    # Zarlent 数据销售数据库（zarlent.com/data-sales-database）是
    # 90 笔数据交易记录的可搜索列表页（筛选/排序/图表/下载 CSV），
    # 本身不提供转换、编辑、生成或计算功能；按“不收目录页/列表页”
    # 口径拦；只拦这一条精确链接，站内估值计算器页不在此列
    "https://zarlent.com/data-sales-database",
    "https://www.zarlent.com/data-sales-database",
    # NakamaOps（nakamaops.com）首页是 Advent of Kubernetes 课程
    # 列表（Day 1–24），本身是课程目录页，不是直接可用的工具；
    # 按“不收目录页”口径拦根地址；只拦这一条精确链接
    "https://nakamaops.com",
    "https://www.nakamaops.com",
    # 程序员七宗罪测验（7deadlysins.me/programmer-deadly-sins-quiz）
    # 是 12 题互动测验，纯游戏/娱乐，没有工具功能；按游戏口径一律拦；
    # 只拦这一条精确链接，不封 7deadlysins.me 整个域名
    "https://7deadlysins.me/programmer-deadly-sins-quiz",
    "https://www.7deadlysins.me/programmer-deadly-sins-quiz",
    # 2026-12-02 00:37 CST 轮自查补封：
    # intro-to-cerny（empath-nirvana.github.io/intro-to-cerny）是
    # 自动机与 Černý 猜想的互动讲解页（标题自述 "A playful
    # introduction to automata and the Černý conjecture"），本质是
    # 一篇带交互演示的科普文章，页上没有能用来完成任务的工具功能；
    # 按“不收文章”口径拦；只拦这一条精确链接，不封整个域名
    "https://empath-nirvana.github.io/intro-to-cerny",
    # 2026-12-01 23:37 CST 轮自查补封（浏览器实测确认）：
    # WINQPen（turyon-tech-labs.github.io/winqpen/player.html）是
    # WebGL 故事播放器演示（播技术讲解故事、播放/暂停/字幕），页上
    # 没有能用来完成任务的工具功能，底层 winqpen.js 需 git clone +
    # npm 安装才能用；按“不收演示页、不收需下载安装的工具”口径拦；
    # 只拦这一条精确链接（含/不含查询参数各一），不封整个域名
    "https://turyon-tech-labs.github.io/winqpen/player.html?s=winqpen-architecture",
    "https://turyon-tech-labs.github.io/winqpen/player.html",
    # 2026-12-01 22:37 CST 轮自查补封：
    # BoldBoi（boldboi.com）是纯格斗游戏（浏览器里的火柴人
    # beat-'em-up，WASD 移动、P 出拳、O 踢腿、J 跳跃），点开只能
    # 玩游戏、没有能用来完成任务的工具功能，纯游戏，按游戏口径
    # 一律拦；只拦这一条精确链接，不封 boldboi.com 整个域名
    "https://boldboi.com",
    "https://www.boldboi.com",
    # 2026-12-01 21:37 CST 轮自查补封（浏览器实测确认）：
    # 10decoders 企业现代化页（10decoders.com/enterprise-modernization）
    # 是外包服务商的营销页（评估、重构、迁移服务介绍、客户证言、FAQ、
    # 联系方式），页上没有任何能直接用的工具功能；按“不收营销/服务
    # 介绍页”口径拦；只拦这一条精确链接，不封 10decoders.com 整个域名
    "https://10decoders.com/enterprise-modernization",
    "https://www.10decoders.com/enterprise-modernization",
    # 2026-12-01 19:07 CST 轮自查补封（浏览器实测确认）：
    # Xiaomi-Lens-0（xiaomi-research.github.io/xiaomi-lens-0）是
    # 小米 4B 视觉定位模型的项目介绍页（能力说明、录制的样本回
    # 放、方法、评测分数与引用格式），页上没有能直接试用的工具，
    # 模型本身需下载 checkpoint 后微调使用；按“不收模型页、不收
    # 需下载安装的工具”口径拦；只拦这一条精确链接
    "https://xiaomi-research.github.io/xiaomi-lens-0/?ref=producthunt",
    "https://xiaomi-research.github.io/xiaomi-lens-0",
    # 2026-12-01 19:07 CST 轮自查补封（浏览器实测确认）：
    # Age of Empires II browser port（shellbear.me/aoe2）是纯游戏
    # （\"Free demo: Random-map games against the computer on
    # Yucatan\"，浏览器里打帝国时代 II 遭遇战），点开只能玩游戏、
    # 没有能用来完成任务的工具功能，纯游戏，按游戏口径一律拦；
    # 只拦这一条精确链接，不封 shellbear.me 整个域名
    "https://shellbear.me/aoe2",
    "https://www.shellbear.me/aoe2",
    # 2026-12-01 19:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Dense-Armor stats 页（tatopenn-cell.github.io/Dense-Armor/
    # stats/stable_variance）是深度学习库 stable_var 的基准测试
    # 说明/文档页（通篇讲方差公式、论文对照与 TPU/GPU 测试数据），
    # 本页没有可直接用的工具功能，库本身需安装使用；按“不收文
    # 章/文档页、不收需下载安装的工具”口径拦；只拦这一条精确
    # 链接，不封 tatopenn-cell.github.io 整个域名
    "https://tatopenn-cell.github.io/Dense-Armor/stats/stable_variance",
    # 2026-12-01 19:07 CST 轮自查补封（浏览器实测确认）：
    # Apple Music Replay（replay.music.apple.com）是 Apple Music
    # 年度回顾页（按国家/地区选入口、需登录后看个人年度听歌
    # 总结），属于内容回顾页、没有可直接用的工具功能，按口径
    # 拦；只拦这一条精确链接
    "https://replay.music.apple.com/?ref=producthunt",
    "https://replay.music.apple.com",
    # 2026-12-01 12:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # Cribbage Online（cribbageonline.site）是纯克里比奇纸牌游戏
    # （"Play a full game of six-card cribbage online, free, against
    # a computer opponent"，先到 121 分获胜），点开只能打牌、没有
    # 能用来完成任务的工具功能，纯游戏，按游戏口径一律拦；只拦
    # 这一条精确链接
    "https://cribbageonline.site",
    "https://www.cribbageonline.site",
    # 2026-12-01 12:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # Gantta-Claus（dawnofthe.dad/gantta-claus）是圣诞玩具工厂排程
    # 游戏（"Your Objective: Finish every toy before the red Ship
    # line"，拖步骤分给精灵、找 Mrs. Claus 要提示、Call Ganttalf
    # 拿通关路线），核心是过关玩法、不是能用来管真实项目的甘特
    # 工具，纯游戏，按游戏口径一律拦；只拦这一条精确链接，不封
    # dawnofthe.dad 整个域名
    "https://dawnofthe.dad/gantta-claus",
    "https://www.dawnofthe.dad/gantta-claus",
    # 2026-12-01 11:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Dominoes Game Online（dominoesgame.online）是纯多米诺骨牌
    # 游戏（"Free dominoes vs the computer in your browser"，
    # Draw/Block 两种玩法、三档电脑难度、先到 100 分获胜），点开
    # 只能玩牌、没有能用来完成任务的工具功能，纯游戏，按游戏口
    # 径一律拦；只拦这一条精确链接
    "https://dominoesgame.online",
    "https://www.dominoesgame.online",
    # 2026-12-01 10:07 CST 轮自查补封：
    # DevHunt API 占位条目“New Item 27”，标题是占位符、摘要是
    # “Some text”重复填充、链接是 devhunt.org 首页（工具目录站
    # 本身），三项全中、不是能直接用的工具；只拦这一条精确链接，
    # devhunt.org 的其他工具页（经 API 正常返回的）不受影响
    "https://devhunt.org",
    "https://www.devhunt.org",
    # 2026-12-01 06:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Launch Roulette（launchroulette.io）是产品发布捉对投票游戏
    # （"Head-to-head product launches, paired randomly"，攒够 8 个
    # 发布才开局、用户投票定胜负），核心玩法是投票对决、娱乐向，
    # 不是能用来完成任务的工具，与本轮已封的 Rinderr 滑动投票同
    # 类，按口径拦
    "https://launchroulette.io",
    "https://www.launchroulette.io",
    # 2026-12-01 06:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Win the Minute（wintheminute.com）是玩票 BTC 预测市场游戏
    # （"How to play"：每分钟一局，买 UP/DOWN 份额、赢了得 1 credit、
    # 今日盈利排行榜），纯游戏，按游戏口径一律拦
    "https://wintheminute.com",
    "https://www.wintheminute.com",
    # 2026-12-01 06:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # L'Eco di Turing（il-quotidiano.web.app）是 AI alignment 主题的
    # 每日简报/资讯站（"Autonomous daily briefing"，附卖书推广），
    # 只有可读内容、没有可直接用的工具功能，按“不收文章/新闻”口
    # 径拦
    "https://il-quotidiano.web.app",
    "https://www.il-quotidiano.web.app",
    # 2026-12-01 06:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # PuzzleSpree（puzzlespree.com）是“和亲友竞技解谜游戏”
    # （Competitive puzzle games），纯游戏，按游戏口径一律拦
    "http://puzzlespree.com",
    "https://puzzlespree.com",
    "http://www.puzzlespree.com",
    "https://www.puzzlespree.com",
    # 2026-12-01 06:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Rinderr（rinderr.com/en/swipe）是订婚戒指滑动投票站
    # （swipe deck、740K votes），核心玩法是刷戒指投票、娱乐向，
    # 不是能用来完成任务的工具，按口径拦；只拦这一条链接，不封
    # rinderr.com 整个域名
    "https://rinderr.com/en/swipe",
    "https://www.rinderr.com/en/swipe",
    # 2026-12-01 05:07 CST 轮热点榜自查补封（curl 实测确认）：
    # HumanDex（humandex.ai/hn）是“3 个 AI 如何评价 HN 求职帖作者”的
    # 研究结果页（逐人对照 AI 回答与本人自述，可按 HN 用户名查询），
    # 本质是分析报告/文章页，不是能直接用的工具；humandex.ai 根站
    # 本身是“让 AI 找得到你的资料”工具，所以只拦 /hn 这一条链接，
    # 不封 humandex.ai 整个域名
    "https://humandex.ai/hn",
    "https://www.humandex.ai/hn",
    # 2026-12-01 05:07 CST 轮热点榜自查补封（curl 实测确认）：
    # MergeLock（darkvectorcognition.ai/mergelock）是“确定性 PR 与远程
    # MCP 完整性引擎”的营销/售卖页（Starter 试用起价、商业服务、在线
    # 购买产品），本身是装进仓库的 PR 门禁服务 + MCP 门禁，点开用不
    # 了工具；与已封的 Hookr、TokLab 等纯 API/MCP 平台同类；只拦这
    # 一条链接，不封 darkvectorcognition.ai 整个域名
    "https://darkvectorcognition.ai/mergelock",
    "https://www.darkvectorcognition.ai/mergelock",
    # 2026-12-01 01:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # LinkedIn 免费工具合集（linkedinlikes.com/linkedin-free-tools）
    # 是 24 个工具的合集/目录页：本页没有可直接用的工具功能，点开
    # 只能看到工具列表与介绍、再点进各工具子页；另掺“点赞互换/互关
    # 社群”推广，按“不收目录页”口径拦；该站各工具子页本身是真工具
    # （如 post preview、character counter），所以只拦这一条链接，
    # 不封 linkedinlikes.com 整个域名
    "https://linkedinlikes.com/linkedin-free-tools",
    "https://www.linkedinlikes.com/linkedin-free-tools",
    # 2026-12-01 00:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Stated（stated-lang.github.io）是受控英语转 Go 代码的编程语言
    # 首页（文档 + 示例，无在线编辑器/试玩入口），编译器须本地安装、
    # 生成代码要“用普通工具链编译”，不是浏览器里能直接用的工具，
    # 与 tyruslang.org 同类；github.io 是共享域名，只拦这一条链接，
    # 不封整个域名
    "https://stated-lang.github.io",
    "https://www.stated-lang.github.io",
    # 2026-11-30 17:37 CST 轮热点榜自查补封（curl 实测确认）：
    # KeepSurviv /001（keepsurviv.eu/001）是俄语离线避难所备忘页
    # （地下室/ укрытии 求生指南：灯光、灰尘、寒冷、小伤口、通讯、
    # 被埋压时怎么办），静态资讯页，没有可交互的工具功能，按“不收
    # 文章/指南页”口径拦；只拦这一条链接，不封 keepsurviv.eu 整个域名
    "https://keepsurviv.eu/001",
    "https://www.keepsurviv.eu/001",
    # 2026-11-30 15:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Moon Quest（cyberhx-spacectf.vercel.app）是像素太空平台游戏
    # （方向键移动、空格跳跃、X 发射激光、打外星人升级武器、LEVEL 1 /
    # 红心 / 金币 HUD），纯游戏，按游戏口径一律拦；标题门同步加
    # platformer 规则；只拦这一条链接，绝不封 vercel.app 整个域名
    "https://cyberhx-spacectf.vercel.app",
    "https://www.cyberhx-spacectf.vercel.app",
    # platform.ikawn.com/signin 是 Show HN 条目链到的登录页（/signin），
    # 登录墙不是能直接用的工具，按“不收登录墙”口径拦；只拦这一条
    # 链接，不封 ikawn.com 整个域名
    "https://platform.ikawn.com/signin",
    "https://www.platform.ikawn.com/signin",
    # 2026-11-30 07:37 CST 轮热点榜自查补封：
    # Gully Cricket（varun.ca/gully-cricket）是浏览器街头板球游戏
    # （选队、选难度、Play 开始），纯游戏，按游戏口径一律拦；只拦这
    # 一条链接，不封 varun.ca 整个域名
    "https://varun.ca/gully-cricket",
    "https://www.varun.ca/gully-cricket",
    # 2026-11-30 03:37 CST 轮热点榜自查补封：
    # Lettersmash（lettersmash.app）是浏览器单词拼字游戏，纯游戏，按
    # 游戏口径一律拦；只拦这一条链接，不封 lettersmash.app 整个域名
    "https://lettersmash.app",
    "https://www.lettersmash.app",
    # ChessTopia（lusob.github.io/chesstopia）是 Polytopia 式策略棋盘
    # 游戏（国际象棋解谜攻占地图），纯游戏，按游戏口径一律拦；只拦这
    # 一条链接，不封 lusob.github.io 整个域名
    "https://lusob.github.io/chesstopia",
    "https://www.lusob.github.io/chesstopia",
    # 2026-11-30 03:07 CST 轮热点榜自查补封：
    # Tiberava（tiberava.online）是古代城市建造游戏，纯游戏，按游戏口径
    # 一律拦；标题门已同步加 city builder game 规则；只拦这一条链接，
    # 不封 tiberava.online 整个域名
    "https://tiberava.online",
    "https://www.tiberava.online",
    # 2026-11-30 01:07 CST 轮热点榜自查补封：
    # DungeonSlash（dungeonslash.noghartt.dev）是程序化生成的 Roguelike
    # 地牢爬行浏览器游戏，纯游戏，按游戏口径一律拦；只拦这一条链接，
    # 不封 noghartt.dev 整个域名
    "https://dungeonslash.noghartt.dev",
    "https://www.dungeonslash.noghartt.dev",
    # Interactive GTA 6 Map（interactivegta6map.com）是 GTA 6 游戏世界
    # 地图（赌场、赛道、销赃点），游戏附属内容页，不是能直接用的工具，
    # 按游戏口径一律拦；只拦这一条链接，不封整个域名
    "https://interactivegta6map.com",
    "https://www.interactivegta6map.com",
    # looz（looz.togoder.click，vibe-a-palooza）是浏览器小应用聚合目录
    # （实测：App of the day、Top 5、Something to play 列表，站上本身
    # 没有能直接用的工具功能，只链向别站），按“不收目录页”口径拦；
    # 只拦这一条链接，不封 togoder.click 整个域名
    "https://looz.togoder.click",
    "https://www.looz.togoder.click",
    # 2026-11-30 00:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Rely（think-twice.me/public/rely）是自动化解谜游戏（站方自写 "An
    # automation puzzle game"、PLAY 开始、教程 + 三关场景），核心就是玩
    # 游戏过关，纯游戏，按游戏口径一律拦；只拦这一条链接，不封
    # think-twice.me 整个域名
    "https://think-twice.me/public/rely",
    "https://www.think-twice.me/public/rely",
    # 2026-11-29 22:07 CST 轮热点榜自查补封：
    # Can You Reach Heaven?（canyoureachheaven.com）是神秘叙事竞逐页
    # （"I was given a book"、"has entered the race"），纯游戏/解谜体验，
    # 不是能直接用的工具，按游戏口径一律拦；只拦这一条链接
    "https://canyoureachheaven.com",
    "https://www.canyoureachheaven.com",
    # 2026-11-29 17:37 CST 轮热点榜/时间线自查补封（周日批量上新 48 条，
    # 实测确认 11 个泄漏；标题均不露痕迹，人工抽查发现）：
    # Slew（slew.games）是梗图游戏站（"Slew makes meme games"，6 款
    # 浏览器小游戏 + 梗讲解），纯游戏，按游戏口径一律拦；只拦这一条
    # 链接，不封 slew.games 整个域名
    "https://slew.games",
    "https://www.slew.games",
    # Daily Dive Answers（dailydiveanswers.com）是 Krillion 每日问答
    # 游戏的答案页（7 道提示 + 分级答案与分数），游戏附属内容页，
    # 不是工具；只拦这一条链接，不封整个域名
    "https://dailydiveanswers.com",
    "https://www.dailydiveanswers.com",
    # Quiet Moon（chengyue.netlify.app）是塔罗/每日抽牌占卜应用
    # （"Draw a card"、每日牌/三牌/四牌解读，仅供娱乐与自我反思），
    # 娱乐占卜、无工具产出；只拦这一条链接，不封 netlify.app
    "https://chengyue.netlify.app",
    # Kepigame（kepigame.co）是猜年龄浏览器游戏（"I Know Your Age"，
    # 回答流行文化问题猜年龄），纯游戏，按游戏口径一律拦；只拦这一条
    # 链接，不封整个域名
    "https://kepigame.co",
    "https://www.kepigame.co",
    # I Know Your Age（iknowyourage.cc）是猜年龄小游戏（10 个互动挑战
    # 得出三项年龄分数），与 Kepigame 同类，纯游戏，按游戏口径一律拦；
    # 只拦这一条链接，不封整个域名
    "https://iknowyourage.cc",
    "https://www.iknowyourage.cc",
    # Krillion Lab（krillionlab.com）是 Krillion 每日稀有答案问答游戏
    # （7 道提示、25 秒一题、按稀有度计分），纯游戏，按游戏口径一律拦；
    # 只拦这一条链接，不封整个域名
    "https://krillionlab.com",
    "https://www.krillionlab.com",
    # Krillion Online（krilloon.com）是 Krillion 游戏的非官方接入页
    # （嵌入 PlayDaily 玩家，七道问答、按稀有度计分），纯游戏，按游戏
    # 口径一律拦；只拦这一条链接，不封整个域名
    "https://krilloon.com",
    "https://www.krilloon.com",
    # House Pick News（housepicknews.com）是韩国房地产新闻/ 분양 정보
    # 内容站（全国楼盘与样板房资讯），阅读型内容站，不是工具；只拦
    # 这一条链接，不封整个域名
    "https://housepicknews.com",
    "https://www.housepicknews.com",
    # Palmystique（palmystique.com）是掌纹占卜应用（"Palm Reading"，
    # 掌纹解读），娱乐占卜、无工具产出，与 Quiet Moon 同类；只拦这一条
    # 链接，不封整个域名
    "https://palmystique.com",
    "https://www.palmystique.com",
    # IQTestMetric（iqtestmetric.com）是在线 IQ 测试/推理测验站
    # （30 题、20 分钟、出一份推理能力报告），答题得分类测验，无工具
    # 产出；只拦这一条链接，不封整个域名
    "https://iqtestmetric.com",
    "https://www.iqtestmetric.com",
    # levsolbotturnkey（chainledger.jup7-ctrl-11e7d747.workers.dev）
    # 是 Solana 交易机器人源码售卖页（JUP7 $20、SOL Sniper $25，
    # 自托管源码、须下载安装到本机运行），售卖页 + 自托管工具，
    # 不是浏览器里能直接用的工具；只拦这一条链接，不封 workers.dev
    "https://chainledger.jup7-ctrl-11e7d747.workers.dev",
    # Aide（aide.tinyapps.space）是 Mac 桌面活动监视器（菜单栏指示器，
    # "Download demo"、"$9.99 license"、macOS 13+），须下载安装到 Mac
    # 才能用，不是浏览器里能直接用的工具；标题 "Aide" 不露痕迹，实测
    # 确认（2026-11-29 17:37 CST 轮：11-24 归档复查发现）；只拦这一条
    # 链接，不封 tinyapps.space（ref 参数版与裸地址都拦）
    "https://aide.tinyapps.space/?ref=producthunt",
    "https://aide.tinyapps.space",
    # SheetReply（sheetreply.netlify.app）是 $79 一次性付费的 Google
    # 表格 + Apps Script 线索回复套件售卖页（Gumroad 结算），产品是装
    # 进自己 Google 账号的表格模板与脚本，不是点开就能在网站上用的
    # 工具，站内免费计算器只是附带；按售卖页拦（2026-11-29 17:37 CST
    # 轮：当日时间线混入，实测确认）；只拦这一条链接，不封 netlify.app
    "https://sheetreply.netlify.app",
    # Trainwage（trainwage.com）是 AI 训练零工指南/盘点站（31 个
    # 项目的手工核查：时薪、开放国家、风险提示 + 对比表），整站是
    # 阅读型指南内容，没有访客能输入并得到结果的工具功能；只拦这一条
    # 链接，不封整个域名（2026-11-29 17:37 CST 轮：当日时间线混入，
    # 实测确认）
    "https://trainwage.com",
    "https://www.trainwage.com",
    # 2026-11-29 15:37 CST 轮热点榜自查补封：Cicada Kata
    #（cicadakata.com）标题自述 \"a match-3 game\"，是三消配对游戏加
    # 密码线索，除游玩外没有任何工具产出，纯游戏，按游戏口径一律拦；
    # 只拦这一条链接，不封 cicadakata.com 整个域名
    "https://www.cicadakata.com",
    "https://cicadakata.com",
    # 2026-11-29 15:37 CST 轮热点榜自查补封：Halifax Kakuro
    #（halifax-kakuro.com/puzzle）是数独类 Kakuro 谜题游玩站（作者自述
    # 花一夏天做了百万道 Kakuro 谜题），除答题玩法外没有任何工具产出，
    # 纯游戏，按游戏口径一律拦；只拦这一条链接，不封 halifax-kakuro.com
    # 整个域名
    "https://halifax-kakuro.com/puzzle",
    "https://www.halifax-kakuro.com/puzzle",
    # 2026-11-29 13:07 CST 轮热点榜自查补封：hzn.jero.zone/50683627
    # 是 Horizontal News 阅读器内某条 HN 帖子的深链，与榜内已有的
    # hzn.jero.zone 根地址是同一工具，重复占位；只拦这一条深链，
    # 不封 hzn.jero.zone 整个域名
    "https://hzn.jero.zone/50683627",
    "https://www.hzn.jero.zone/50683627",
    # 2026-11-29 08:07 CST 轮热点榜自查补封：Receiving End Game
    #（reg.dendroids.com）是模拟“奇点来临是什么感觉”的纯游戏，除游玩
    # 外没有任何工具产出，按游戏口径一律拦；只拦这一条链接，不封
    # dendroids.com 整个域名
    "https://reg.dendroids.com",
    "https://www.reg.dendroids.com",
    # 2026-11-29 07:07 CST 轮人工抽查封禁：SUMOMARKET
    #（moai.studio/SUMOMARKET）是寿司相扑实时预测市场游戏（下注猜胜负），
    # 纯游戏、无工具产出，按游戏口径一律拦；页面本身也加载失败（Arena
    # unavailable）；只拦这一条链接，不封 moai.studio 整个域名
    "https://moai.studio/SUMOMARKET",
    # 2026-11-29 07:07 CST 轮人工抽查封禁：lmwarden.com/leanprompt/audits
    # 是 leanprompt 的审计报告页（32 个开源应用 LLM token 浪费审计结果
    # 列表），是文章/报告页不是能直接用的工具；只拦这一条链接，不封
    # lmwarden.com 整个域名（leanprompt 本身另议）
    "https://lmwarden.com/leanprompt/audits",
    "https://www.lmwarden.com/leanprompt/audits",
    # 2026-11-29 04:37 CST 轮热点榜自查补封：elliotbonneville.com/
    # a-715-painting 是个人博客长文（讲作者花 $715 代币让 AI 画一幅画
    # 的过程），是文章不是能直接用的工具；只拦这一条链接，不封整个域名
    "https://elliotbonneville.com/a-715-painting",
    "https://www.elliotbonneville.com/a-715-painting",
    # 2026-11-29 04:07 CST 轮人工抽查封禁：Character Jam
    #（characterjam.com）是 AI 角色聊天娱乐页（挑两个角色、AI 让他们你一言
    # 我一语聊下去、边读边生成），除阅读消遣外没有任何工具产出（无转换、
    # 无生成文件、无计算、无编辑），属娱乐玩具而非工具站，按“只收能直接用
    # 的工具网站”口径拦；实测通过（页面能打开）属于语义泄漏；整站就是这
    # 一个娱乐页，根域与 www 一起封
    "https://characterjam.com",
    "https://www.characterjam.com",
    # 2026-11-29 06:37 CST 轮热点榜自查补封：Venndetta
    #（trost.co/venndetta）是每日维恩图猜谜游戏（按真实数据猜集合大小），
    # 纯游戏、无工具产出，按“纯游戏不算工具，一律拦下”口径拦；只拦这一条
    # 链接，不封 trost.co 整个域名
    "https://trost.co/venndetta",
    # 2026-11-29 03:37 CST 轮人工抽查封禁：The Silent Healing Room
    #（1heal.org/silent-healing-room.html）只是一个“和陌生人一起静坐”
    # 的静默陪伴页，没有任何工具功能（无转换、无生成、无计算、无编辑），
    # 属体验页而非工具站，按“只收能直接用的工具网站”口径拦；实测通过
    # （页面能打开）属于语义泄漏；只拦这一条链接，不封 1heal.org 整个域名
    "https://1heal.org/silent-healing-room.html",
    "https://www.1heal.org/silent-healing-room.html",
    # 2026-11-29 02:37 CST 轮人工抽查封禁：Spot the Typo
    #（headlineredline.com/spot-the-typo）是找新闻标题错字的小游戏（标题
    # 自带 "(Game)" 后缀、页面带计时器比拼找错），除答题玩法外没有任何工具
    # 产出，纯游戏，按游戏口径一律拦；标题门已同步加 "\(game\)" 规则；只拦
    # 这一条链接，不封 headlineredline.com 整个域名
    "https://headlineredline.com/spot-the-typo",
    "https://www.headlineredline.com/spot-the-typo",
    # 2026-11-28 21:37 CST 轮人工抽查封禁：Math Frogs（mathfrogs.com）
    # 是儿童数学练习游戏（站方自述 "math practice game"，玩法是倒计时内
    # 答题让荷叶接住掉落的青蛙，计分+连对 streak），除答题玩法外没有任
    # 何工具产出（无可打印练习题、无生成器/计算器），纯游戏，按游戏口径
    # 一律拦；标题 "Math Frogs" 本身不露游戏信号，标题门拦不住，只拦这
    # 一条链接，不封 mathfrogs.com 以外；同批另两条数学站留：MathBrawlz
    # 与 MathFun 均带可打印练习题（MathBrawlz 还有互动教学白板），属带
    # 工具属性的游戏化工具，按中间路线保留；Block Blast Solver 是截图
    # 解题工具本身，不是游戏，保留
    "https://mathfrogs.com",
    "https://www.mathfrogs.com",
    # 2026-11-28 21:07 CST 轮人工抽查封禁（浏览器实测确认）：Luciole Mono
    #（scriptor-pro.github.io/luciole-mono）是等宽终端字体 specimen 页，
    # 页面主体是 Download（四个 .ttf 文件）+ Install（下载后拷到字体目录
    # 再到终端设置里选用），字体本身必须下载安装才能用，按“需要下载安装
    # 的工具不算”口径拦；页面虽有“Type your own text”预览框，那只是字
    # 体展示不是工具功能；只拦这一条链接，不封 scriptor-pro.github.io
    # 整个域名
    "https://scriptor-pro.github.io/luciole-mono",
    # 2026-11-28 16:07 CST 轮人工抽查封禁：Microsoft-Decision-1.1
    #（commandline.microsoft.com/microsoft-decision-model-ga）是微软开发
    # 者博客上的模型发布公告文章（宣布决策模型 GA、上线 Foundry 与
    # OpenRouter），页面本身是文章不是能直接用的工具站，按“不收文章”
    # 口径拦；实测通过（页面能打开、无下载信号）属于语义泄漏；只拦这
    # 一条链接，不封 commandline.microsoft.com 整个域名
    "https://commandline.microsoft.com/microsoft-decision-model-ga",
    "https://commandline.microsoft.com/microsoft-decision-model-ga/?ref=producthunt",
    "https://www.commandline.microsoft.com/microsoft-decision-model-ga",
    "https://www.commandline.microsoft.com/microsoft-decision-model-ga/?ref=producthunt",
    # 2026-11-28 12:07 CST 轮人工抽查封禁：Flokk Hunter
    #（www.zeitgames.com/games/flokk-hunter）是浏览器潜行游戏（标题自写
    # “a browser stealth game about surveillance cameras”，躲监控摄像头
    # 潜行），纯游戏，按游戏口径一律拦；zeitgames.com 本身是游戏站，只拦
    # 这一条链接，不封整个域名；标题门同步加 stealth game 规则
    "https://www.zeitgames.com/games/flokk-hunter",
    "https://zeitgames.com/games/flokk-hunter",
    # 2026-11-28 08:07 CST 轮人工抽查封禁：Vending Bench
    #（vending-bench-game.flo.st）是 Prosus Vending Bench 基准的真人
    # 可玩版，站方自述“This independent game lets you play”，经营自动
    # 售货机生意、30 天模拟、与 AI 模型比拼分数，纯游戏，按游戏口径一
    # 律拦；Hypereffect 演示页（hypereffect.dev/demo）是 Rust hypereffect
    # 库的三个 WASM 小应用演示，只是框架功能展示，不是能直接用的工具，
    # Show HN 帖子介绍的是一门嵌入式 UI 语言本身，按“不收文章/演示”
    # 口径拦；两条都是热点榜新到条目，实测确认后封禁；只拦这两条链接，
    # 不封整个域名
    "https://vending-bench-game.flo.st",
    "https://www.vending-bench-game.flo.st",
    "https://hypereffect.dev/demo",
    "https://www.hypereffect.dev/demo",
    # 2026-11-28 15:37 CST 轮人工抽查封禁（浏览器实测确认）：
    # gameplayzone-dfq.pages.dev 是 HTML5 游戏门户（动作、经营类游戏
    # 列表，另有 +18 社交赌场分区），纯游戏站，按游戏口径一律拦；是
    # pages.dev 部署子域，只拦这一条链接，不封整个 pages.dev；
    # monkeycat.sites.xryptokat.com 是 $MONKAT 迷因币营销页（代币合约
    # 地址、Solscan 链接，表情包生成器只是配菜），是加密代币营销页不
    # 是通用工具；是 xryptokat.com 的部署子域，只拦这一条链接；
    # matchaty.pages.dev 是阿拉伯语足球比分新闻站（赛程、赛果、新闻与
    # 预测），是体育新闻内容站不是工具；是 pages.dev 部署子域，只拦
    # 这一条链接；daliliya.com 是阿拉伯语综合门户首页（指南、职业目录、
    # 奖学金搜索、工具导航），标题写的“Franco–Arabic Converter”转换
    # 器并不在该链接上，链到的首页本身不是能直接用的工具，按“链接必
    # 须直达工具本身”口径拦首页这一条；站内转换器等工具页若被信源直链
    # 仍可收，只拦根地址与 www 根地址
    "https://gameplayzone-dfq.pages.dev",
    "https://monkeycat.sites.xryptokat.com",
    "https://matchaty.pages.dev",
    "https://daliliya.com",
    "https://www.daliliya.com",
    # 2026-11-28 04:37 CST 轮人工抽查封禁：After Proof
    #（labs.opentangle.com/after-proof）是“数学新发现故事”的免费有声书
    # 与电子书，点开是听书房（JS 空壳页、“Loading the listening room…”），
    # 内容本身就是书/音频，不是能直接用的工具，按“不收文章/内容”口径拦；
    # 标题门同步加 audiobook 规则；只拦这一条链接，不封整个域名
    "https://labs.opentangle.com/after-proof",
    # 2026-11-28 03:37 CST 轮人工抽查封禁：Journey To Europa
    #（journeytoeuropa.com）是关于欧罗巴快船任务的互动 3D 叙事页，
    # 点开只能看任务故事的可视化，没有能直接用的工具功能，属于互动
    # 文章/内容页而非工具站，按“不收文章”口径拦；只拦这一条链接，
    # 不封整个域名
    "https://journeytoeuropa.com",
    "https://www.journeytoeuropa.com",
    # 2026-11-28 01:37 CST 轮人工抽查封禁：Krillion Unlimited
    #（dailyplay.org/krillion）是稀有答案问答游戏（七道开放题、每题
    # 25 秒，按答案稀有度计分、可多人对战），站方自述“Free Game”、
    # “Original daily practice games”，纯游戏，按游戏口径一律拦；
    # Snibbly（snibbly.com）是免费浏览器小游戏站，主打“I Know Your
    # Age”（答 12–24 道怀旧线索猜年龄），纯游戏，按游戏口径一律拦；
    # 两条都是热点榜新到条目，实测确认后封禁；只拦这两条链接，不封
    # 整个域名
    "https://dailyplay.org/krillion",
    "https://www.dailyplay.org/krillion",
    "https://snibbly.com",
    "https://www.snibbly.com",
    # 2026-11-28 01:07 CST 轮人工抽查封禁：GPT Plays Civilization
    #（civ-bot.varchas.fyi）是看语言模型打《文明》游戏的研究展示站，
    # 点开只能看对局回放和统计，没有能直接用的工具，纯游戏内容，按游
    # 戏口径一律拦；King − Man（kingminusman.com）是每日词向量类比猜
    # 词谜游戏（king − man + woman = queen，每天 10 局），纯游戏，按
    # 游戏口径一律拦；两站整个域名就是游戏，www 与非 www 各拦一条
    "https://civ-bot.varchas.fyi",
    "https://www.civ-bot.varchas.fyi",
    "https://kingminusman.com",
    "https://www.kingminusman.com",
    # 2026-11-27 23:07 CST 轮人工抽查封禁：Paper Sky Rally（paperskyrally.com）
    # 是免费多人纸飞机竞速游戏（12 条赛道、赢比赛赚积分、特技回充加速），
    # 首页自述“a free paper plane racing game”，纯游戏，按游戏口径一律拦；
    # 标题门同步加 racer 规则；只拦这一条链接，不封整个域名
    "https://paperskyrally.com",
    "https://www.paperskyrally.com",
    # 2026-11-27 22:07 CST 轮人工抽查封禁：Teach Your Kid Electronics
    #（teachyourkidelectronics.com）是手把手教家长和孩子搭面包板电路
    # 的分步教程站（初级/中级/高级共 30 多个实体搭建项目，附零件清单、
    # 术语表和文章），点开是图文教程内容，不是能在浏览器里直接用的工
    # 具，按文章/教程站先例拦；站内面包板示意图只是插图，没有可交互的
    # 仿真器或生成器；只拦这一条链接，不封整个域名
    "https://teachyourkidelectronics.com",
    "https://www.teachyourkidelectronics.com",
    # 2026-11-27 17:37 CST 轮人工抽查封禁：Pangolinfo（pangolinfo.com）
    # 是实时 Amazon 抓取 API 平台（“Scraper API & MCP Skills for AI
    # Agents”，接 Claude/Cursor 或数据管道用），纯 API 服务，点开的站
    # 本身不是能在浏览器里直接用的工具，按纯 API 平台（TokLab）先例拦；
    # X-PHY（x-phy.com）是硬件级网络安全产品公司的营销站，卖的是硬件
    # 防护方案，站上没有能直接用的工具，按产品营销页先例拦；两站整个
    # 域名就是泄漏，www 与非 www 各拦一条
    "https://www.pangolinfo.com",
    "https://pangolinfo.com",
    "https://x-phy.com",
    "https://www.x-phy.com",
    # Flexxon（flexxon.com）是工业 SSD/NAND 硬件制造商官网，只有产品
    # 营销页，站上没有任何能直接用的工具，按产品营销页先例拦；
    # EP Journey（epjourney.com）根地址是“What Is an EP?”讲解文章
    # 页，点开是文章不是工具，按文章页先例拦根链接；站内 /tools/
    # 下确有 EP 长度计算器，信源直接链到计算器时仍可收，故不封域名
    "https://flexxon.com",
    "https://www.flexxon.com",
    "https://epjourney.com",
    "https://www.epjourney.com",
    # 2026-11-27 14:07 CST 轮人工抽查封禁：Potluck（potluckpicks.com）
    # 是邀请制的社交分享小游戏——每人带 5 个推荐（视频/歌/书/电影/
    # 游戏/文章）给朋友看，无转换、生成、编辑、计算等任何工具功能，
    # 本质是娱乐社交玩法，且只能凭邀请加入（同 Tabletop 邀请制先例）；
    # 按游戏口径（纯游戏一律拦）封禁；只拦这一条链接，不封整个域名
    "https://potluckpicks.com",
    "https://www.potluckpicks.com",
    # 2026-11-27 13:37 CST 轮：AlexChen Image Bot（alexchen-imgbot-sales.
    # containers.snapdeploy.app）是 Telegram 图片机器人的售卖页（3 张免
    # 费/天、1 USDT = 10 张，TRC20 收款地址），工具本体在 Telegram 里、
    # 需装 Telegram 才能用，点开的页面只是营销/收款页，不是能在浏览器
    # 里直接用的工具，按售卖页 + 需下载安装先例拦；只拦这一条链接，不
    # 封整个 snapdeploy.app 域名
    "https://alexchen-imgbot-sales.containers.snapdeploy.app",
    # 2026-11-27 11:07 CST 轮：EarthCiv（earthciv.org）是“真实世界按策略
    # 游戏方式呈现”的 Civ 风格地图游戏（Surveying the land…，在世界地图
    # 上玩文明式策略），纯游戏，按游戏口径一律拦；只拦这一条链接，不封
    # 整个域名（earthciv.org 本身就是这个游戏）
    "https://earthciv.org",
    "https://www.earthciv.org",
    "https://margeux.com/temporaland/login.html",
    # 2026-11-27 06:07 CST 日报轮：RotateAd（rotate.ad）是付费广告位
    # 轮换网络的售卖页（$2 买永久编号位、$4.99/月横幅网络），点开只能看
    # 销售页、付费后才能加入，本质是付费收录/上榜服务，按 LaunchPulse
    # （付费目录代投售卖页）先例拦；只拦这一条链接，不封整个域名
    "https://rotate.ad",
    # 2026-11-22 09:37 CST 轮实测封禁：erikbethke.com/coreweave 是
    # CoreWeave GPU 租赁经济学的交互分析长文（相位图 + 滑杆 + 图表，
    # 讲一家公司的 10-Q 财报），不是能直接用的工具；标题“Show HN: A
    # phase diagram of CoreWeave's GPU economics”不露文章痕迹，标题门
    # 与实测信号都拦不住，人工抽查封禁；erikbethke.com 是个人站，只拦
    # 这一条链接，不封整个域名
    "https://erikbethke.com/coreweave/index.html",
    # 2026-11-26 08:07 PST 轮：themouseless.dev/vim 是《Learning to Play
    # Vim》一书的售书页（介绍章节、练习、纸质版、订阅通知、可退款），不是
    # 能直接用的工具；标题“I wrote an entire Vim manual over 4 years”
    # 不露书的痕迹，标题门与实测信号都拦不住，人工抽查封禁；
    # themouseless.dev 是作者个人博客站，只拦这一条链接，不封整个域名
    "http://themouseless.dev/vim",
    "https://themouseless.dev/vim",
    # 2026-11-26 15:07 PST 轮：Turkey Trot（turkey-trot.replit.app）是
    # 感恩节主题街机游戏（HARVEST ARCADE，躲厨师农夫、收集金玉米、打
    # Neon Chef），纯游戏，按游戏口径一律拦；只拦这一条链接，不封
    # replit.app 整个域名
    "https://turkey-trot.replit.app",
    # 2026-11-26 18:07 PST 轮：Pardon Me（pardonme.shiptiffin.app）是
    # 感恩节主题游戏（扮演火鸡躲农夫、奶奶、狗和叔叔，撑到日落、拿南瓜
    # 砸追兵），纯游戏，按游戏口径一律拦；标题带 game、摘要也明说玩法，
    # 但标题门与实测都放行（页面本身就是可玩的游戏），热点榜自查补封；
    # 只拦这一条链接，不封 shiptiffin.app 整个域名
    "https://pardonme.shiptiffin.app",
    # 2026-11-23 07:07 CST 轮：SlayArcade（slayarcade.com）是 70 个原创
    # 浏览器小游戏合集（免注册、可离线玩），纯游戏，按游戏口径一律拦；
    # 只拦这一条链接，不封整个域名
    "https://slayarcade.com",
    "https://www.slayarcade.com",
    # 2026-11-25 04:07 PST 轮：Disc Unleashed（discunleashed.bindaasgames.com/play）
    # 是浏览器里的极限飞盘游戏（Godot 制作，登录攒等级、飞盘与道具），纯游戏，
    # 按游戏口径一律拦；bindaasgames.com 是游戏站，只拦这一条链接，不封整个域名
    "https://discunleashed.bindaasgames.com/play",
    # 2026-11-25 02:07 PST 轮：Think Complete（think-complete.com）是
    # “每轮 5 道逻辑、概率与博弈论互动谜题”，纯解谜游戏，按游戏口径
    # 一律拦；只拦这一条链接，不封整个域名
    "https://think-complete.com",
    "https://www.think-complete.com",
    # 2026-11-25 03:07 PST 轮：Ashen Hold（blakelapierre.github.io/
    # meridian/hold/play）是可玩的体素 3D 世界入口页（队长、守望者、
    # 战争桌、进谷参战），纯游戏，按游戏口径一律拦；只拦这一条链接，
    # 不封整个域名
    "https://blakelapierre.github.io/meridian/hold/play",
    # 2026-11-25 02:07 PST 轮：GPU Demo Gallery（gpu-demo-gallery.pages.dev）
    # 是 1998–2006 年 23 个显卡演示的合集，在浏览器里跑演示、看效果，
    # 没有任何工具功能（不是转换/生成/计算/编辑类工具），按严格工具-only
    # 标准拦；只拦这一条链接，不封整个域名
    "https://gpu-demo-gallery.pages.dev",
    "https://gpu-demo-gallery.pages.dev/",
    # 2026-11-23 03:37 PST 轮热点榜自查补封（页面实测确认）：
    # DeepRubik（asamarts.github.io/deeprubik）是浏览器里的写实魔方
    # 谜题（拖动转层、空格打乱、回车复位），纯游戏，无解法等工具功能，
    # 按游戏口径一律拦；asamarts.github.io 是个人 GitHub Pages，只拦
    # 这一条链接，不封整个域名
    "https://asamarts.github.io/deeprubik",
    # 2026-11-26 06:07 CST 轮：HeyCube（inxpanse.com/heycube）是给常驻
    # AI 智能体用的个性化信息流服务（"HeyCube works through your agent"），
    # 须注册并接智能体才能用，链到的页面只是营销落地页、浏览器里没有能
    # 直接用的工具；按严格工具-only 标准拦；inxpanse.com 可能另有内容，
    # 只拦这一条链接，不封整个域名
    "https://inxpanse.com/heycube",
    "https://inxpanse.com/heycube/",
    # 2026-11-26 06:07 CST 轮：HN 话题条形图竞逐（iantpe.github.io/
    # hn-topic-race）是 Hacker News 话题趋势的可视化演示（须 Chrome 157
    # 的 HTML-in-Canvas 技术演示），在浏览器里看图表效果、没有任何工具
    # 功能，按严格工具-only 标准拦；iantpe.github.io 是个人 GitHub
    # Pages，只拦这一条链接，不封整个域名
    "https://iantpe.github.io/hn-topic-race?cat=langHist",
    "https://iantpe.github.io/hn-topic-race/?cat=langHist",
    # 2026-11-22 20:37 CST 轮：Dawdle（playdawdle.com）是每日 15 字母拼词
    # 游戏（5 分钟内组词比拼），纯游戏，按游戏口径封禁；实测页面只有玩法
    # 说明与计分规则，无工具功能
    "https://playdawdle.com",
    # 2026-11-22 21:07 CST 轮热点榜自查补封（浏览器实测确认）：vouchgeo.com
    # 根地址是 GEO 工具 Vouch 的等候名单营销页（Invite-only，点开只能加入
    # waitlist，主产品访客用不了），按“点开就能用”标准拦；站内免费小工具
    # 在子路径上（如 schema 检查、llms.txt 生成器），只拦根链接，不封整个域名
    "https://vouchgeo.com",
    # 2026-11-26 02:37 CST 轮：Moneyball Trivia（moneyballtrivia.com）是
    # “群聊竞猜” trivia 问答游戏，纯游戏，按游戏口径一律拦；只拦这一条
    # 链接，不封整个域名
    "https://moneyballtrivia.com",
    "https://www.moneyballtrivia.com",
    # 2026-11-26 01:07 CST 轮：BC-1（cds.bruceblay.com）是浏览器里可玩的
    # Teenage Engineering 风格虚拟 CD 机（按键、放碟、听歌），纯互动玩具/
    # 演示，没有任何工具功能，按严格工具-only 标准拦；只拦这一条链接，
    # 不封整个域名
    "https://cds.bruceblay.com",
    # 2026-11-26 05:37 CST 轮：Codeword（dawnofthe.dad/codeword）是每日
    # 13×13 数字填字谜题（选难度、填字母、排行榜比拼），纯游戏，按游戏口径
    # 一律拦；dawnofthe.dad 是个人站，只拦这一条链接，不封整个域名
    "https://dawnofthe.dad/codeword",
    "https://cds.bruceblay.com/",
    # 2026-11-26 03:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # Pop the AI Bubble（poptheaibubble.com）是“每日金融游戏”：每天 5 条
    # 市场标题，猜真假、下注信心值、按 bps 计分，纯游戏，无工具功能，
    # 按游戏口径一律拦；只拦这一条链接，不封整个域名
    "https://poptheaibubble.com",
    "https://www.poptheaibubble.com",
    # 2026-11-26 01:37 CST 轮：Zoom for R/C（endurance-rc.com）首页是卖
    # 实体硬件的商店（32 Servo Controller $99.99，BUY NOW / ADD TO CART），
    # 链到的根地址本身不是能直接用的工具，按“不收售卖页”拦；站内确有
    # 可直接用的网页工具 RealSequencer（realsequencer.html，舵机序列编辑
    # 器，浏览器实测可编辑、播放预览、导出导入，无需登录/硬件/下载），但
    # 信源链的是商店首页不是它，只拦这一条根链接，不封整个域名；若日后
    # 有信源直接链 realsequencer.html，可按工具本身再审
    "https://www.endurance-rc.com",
    "https://www.endurance-rc.com/",
    "https://endurance-rc.com",
    "https://endurance-rc.com/",
    "https://www.vouchgeo.com",
    # 2026-11-23 00:37 UTC 轮：Lexis World（lexisworld.org）是儿童文字游戏
    # （输入单词、动物跳进来，无广告无奖励循环，免费试用后一次付费），纯游戏，
    # 按游戏口径封禁；浏览器实测确认页面只有玩法说明，无工具功能
    "https://lexisworld.org",
    "https://www.lexisworld.org",
    # 2026-11-22 21:37 CST 轮浏览器实测封禁：Gunport（engineersneedart.com/gunport）
    # 是复古 3D 射击小游戏（瞄准开火、守住船体），纯游戏，按游戏口径一律拦；
    # engineersneedart.com 是个人站，只拦这一条链接，不封整个域名
    "https://engineersneedart.com/gunport",
    # 2026-11-22 22:37 CST 轮自查补封（浏览器实测确认）：ANT IPO Simulator
    # （carllapierre.github.io/clapdaq）是拍手拉升股价的点击小游戏（按空格/
    # 点击/拍手越快股价越高），纯游戏，按游戏口径一律拦；carllapierre.github.io
    # 是个人 GitHub Pages，只拦这一条链接，不封整个域名
    "https://carllapierre.github.io/clapdaq",
    # 2026-11-22 10:07 PST 轮热点榜自查补封：World Map Chess
    # （treegame.net/quick-play/world-map-chess）是 235 国地图上的回合制
    # 策略棋类游戏，纯游戏，按游戏口径一律拦；treegame.net 站内可能还有
    # 别的游戏/工具，只拦这一条链接，不封整个域名
    "https://treegame.net/quick-play/world-map-chess",
    # 2026-11-22 01:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # getlucera.com/iowa-lead-detonation 是爱荷华州陆军铅叠氮化物引爆事件的
    # 风险指数 + 风向互动地图，是围绕单条时事新闻做的可视化报道，不是能反复
    # 用的工具，按只收工具网站标准拦；getlucera.com 本身是数据新闻站，只拦
    # 这一条链接，不封整个域名
    "https://getlucera.com/iowa-lead-detonation",
    # 2026-11-22 11:07 PST 轮热点榜自查补封（页面实测确认）：
    # Mantar（mantar.duobook.co）是多人采蘑菇游戏（吃蘑菇长大、别被吃掉，
    # WASD 移动、徽章收集），纯游戏，按游戏口径一律拦；duobook.co 只拦
    # 这一条链接，不封整个域名
    "https://mantar.duobook.co",
    # 2026-11-25 05:07 CST 轮热点榜自查补封（页面实测确认）：三条泄漏——
    # heysaransh.com 是个人主页/作品集（Saransh Anand 的自我介绍页），不是
    # 能用的工具；canerg.com/projects/betternews 是 BetterNews 的项目介绍页，
    # 产品本身是 iPhone/Android 版 Hacker News 语音聊天应用，不是浏览器里能
    # 直接用的工具；modelxare.com 是去中心化微模型目录（GGUF 文件、需本地
    # 运行时在自己电脑上跑模型），需要下载安装，不符合“完全在网站上就能用”；
    # 三条都只拦精确链接，不封整个域名
    "https://heysaransh.com",
    "https://canerg.com/projects/betternews",
    # 2026-11-25 05:07 PST 轮热点榜自查补封（浏览器实测确认）：Enano
    # （enano.ai）是离线 AI 工具，核心用法是本地 CLI，首页通栏就是
    # brew install / pipx install 安装指令，浏览器里没有能直接用的工具
    # （浏览书单只是内容页）；探查拦不住——站方给 HOTBot 返回 3.6KB 的
    # JS 空壳页，可见文本只有标题一句，安装信号不在服务端 HTML 里，只拦
    # 这一条链接，不封整个域名；另补 pipx_install 探查信号（与 pip_install
    # 同类硬安装信号，之前漏了 pipx 这种包管理器安装写法）
    "https://www.enano.ai",
    "https://enano.ai",
    "https://www.modelxare.com",
    # 2026-11-22 11:07 PST 轮热点榜自查补封（页面实测确认）：
    # ScraperSocial（scrapersocial.com）是社交媒体数据 REST API + 托管 MCP
    # 服务（231 个端点、需注册取 API key 后用 curl/代码调用），根地址是 API
    # 平台的营销/定价页，点开不能直接在浏览器里用，按“纯 API 平台不收”
    # 口径拦（与此前 TokLab 同类处理）；站内或有免费小工具在子路径上，只拦
    # 根链接，不封整个域名
    "https://scrapersocial.com",
    # 2026-11-23 09:37 CST 轮热点榜自查补封：Thanes Quest
    # （thanes-quest.daventry.io）是 80 年代 Skyrim 风浏览器游戏（标题自写
    # “80s-style Skyrim browser game”），纯游戏，按游戏口径一律拦；标题门
    # 已同步加 browser game 规则；daventry.io 本身是游戏引擎站，只拦这一条
    # 链接，不封整个域名
    "https://thanes-quest.daventry.io",
    "https://www.thanes-quest.daventry.io",
    # 2026-11-23 09:37 CST 轮热点榜自查补封：Lotlark（lotlark.app）是每日
    # tile puzzle（标题自写“a daily tile puzzle”），纯游戏，按游戏口径一律
    # 拦；标题门已同步加 tile puzzle 规则
    "https://lotlark.app",
    # 2026-11-26 10:37 CST 轮热点榜自查补封（页面实测确认）：I Know Your
    # Age（iknowyourage.app）是免费在线年龄竞猜问答游戏——按 300+ 怀旧提示
    # （流行文化、童年习惯）答题，贝叶斯推断猜年龄、生成六十年记忆地层卡，
    # 站方自称 "age guessing game"，纯游戏，无工具功能，按游戏口径一律拦；
    # 只拦这一条链接，不封整个域名
    "https://iknowyourage.app",
    "https://www.iknowyourage.app",
    "https://www.lotlark.app",
    # 2026-11-24 05:07 CST 轮自查补封（页面实测确认）：Same Place?
    # （addressmatcher.vercel.app）是“两条地址记录是不是同一地点”的猜谜游戏
    # （按难度计分、连对加分、无限玩下去），本质是人与模型比拼地址匹配的基准
    # 测试游戏，无工具功能，按游戏口径（纯游戏一律拦）封禁；vercel.app 是
    # 托管域名，只拦这一条链接，不封整个域名
    "https://addressmatcher.vercel.app",
    # 2026-11-24 08:37 PST 轮自查补封（页面实测确认）：Laser Grid
    # （lasergrid.app）站名自写“a free laser puzzle game in your browser”，
    # 激光解谜纯游戏，按游戏口径（纯游戏一律拦）封禁；标题门同步加
    # puzzle game 规则；只拦这一条链接，不封整个域名
    "https://lasergrid.app",
    "https://lasergrid.app/?from=rd-hn",
    # 2026-11-24 08:37 PST 轮自查补封（页面实测确认）：SmarToken
    # （thesmartoken.com）是国产 AI 模型的 OpenAI 兼容 API 网关（DeepSeek/
    # Kimi/GLM），首页就是 curl 调用示例、API key 与预付钱包，需取 key 后
    # 用代码调用，浏览器里不能直接用，按“纯 API 平台不收”口径拦（与此前
    # TokLab、ScraperSocial 同类处理）；只拦根链接，不封整个域名
    "https://thesmartoken.com",
    "https://www.thesmartoken.com",
    # 2026-11-23 10:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # FreshGameRadar（freshgameradar.com）首页就是“Latest articles”，全站
    # 是 Roblox 与浏览器游戏的攻略文章和兑换码列表，是游戏资讯/攻略内容站，
    # 不是能直接用的工具网站；标题与实测信号都拦不住，人工抽查封禁
    "https://freshgameradar.com",
    "https://www.freshgameradar.com",
    # 2026-11-23 10:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # Dere Type Quiz（deretypesquiz.com）是 14 题动漫人格测试，答完给一个
    # “dere 类型”与角色配对，是娱乐向测试/小游戏，不是工具网站；按纯游戏
    # 与娱乐向内容不收的口径拦
    "https://deretypesquiz.com",
    "https://www.deretypesquiz.com",
    # 2026-11-22 22:37 PST 轮自查补封（11-23 日报新到条目人工抽查）：
    # FarFlung Play（farflungplay.com）是每日猜国家地理游戏（6 次机会猜
    # 一个隐藏国家），纯游戏，按游戏口径一律拦；标题与实测信号都拦不住
    # （标题不露游戏痕迹、页面能正常加载），人工抽查封禁
    "https://farflungplay.com",
    "https://www.farflungplay.com",
    # 2026-11-24 11:37 PST 轮自查补封（页面实测确认）：
    # Riemann Guides（riemannhypothesissolved.com/guides）是黎曼猜想 Lean
    # 证明的外部指南/文章清单页（23 篇他人写的解读与验证文章列表，附地图
    # 节点数），本质是文章目录页，不是能直接用的工具网站；标题“Guides…
    # tied to a map”不露目录痕迹，标题门与实测信号都拦不住，人工抽查封禁；
    # 只拦这一条链接，不封整个域名（站内地图 riemann.world 另论）
    "https://riemannhypothesissolved.com/guides",
    # 2026-11-24 11:37 PST 轮自查补封（页面实测确认）：Two Divinations
    # （twodivinations.com）是易经、塔罗、占星三合一占卜娱乐站（抽卦、铺牌、
    # 出生星盘），娱乐向占卜内容，不是工具网站；按纯游戏与娱乐向内容不收的
    # 口径拦（与此前 Dere Type Quiz 同类处理）；只拦这一条链接
    "https://www.twodivinations.com",
    "https://twodivinations.com",
    # 2026-11-24 11:37 PST 轮自查补封（页面实测确认）：Speeku
    # （speeku.com）是葡语/英语口音课程站（按地区分的口音课、趣味小课），
    # 本质是课程内容平台，不是点开就能用的工具网站；只拦这一条链接
    "https://www.speeku.com",
    "https://speeku.com",
    # 2026-11-22 22:37 PST 轮自查补封：ported2browser.co 自称“Browser
    # game directory and discovery site”，是浏览器游戏目录站（按类型收录
    # 游戏、不是工具本身），目录页 + 游戏双重不收，只拦根链接
    "https://ported2browser.co",
    "https://www.ported2browser.co",
    # 2026-11-22 22:37 PST 轮自查补封：DSU-X Poker Source
    # （texas-holdem.dsux.com）是德州扑克白标源码售卖页（带品牌定制与多端
    # 交付），游戏 + 源码售卖，按游戏口径与“仓库/源码页不收”拦；只拦这一
    # 条链接，不封 dsux.com 整个域名
    "https://texas-holdem.dsux.com",
    # 2026-11-22 22:37 PST 轮自查补封：Secure AI
    # （secure.chinesepowered.com）是 iPhone/iPad 端 AI 聊天与 PDF 问答
    # 应用的营销页，需下载安装才能用；同站 expose 子域本轮已被实测
    # app_store 信号拦下，只拦这一条链接
    "https://secure.chinesepowered.com",
    # 2026-11-22 22:37 PST 轮自查补封：Private Transcribe
    # （stt.chinesepowered.com）是手机端离线 Whisper 语音转文字应用
    # （“on your phone”），需下载安装才能用；只拦这一条链接
    "https://stt.chinesepowered.com",
    # 2026-11-22 22:37 PST 轮自查补封：PennyCompute（pennycompute.com）
    # 是按任务计费的 FFmpeg/Remotion 云渲染 API（“Pay-per-job cloud
    # API”），纯 API 平台，点开不能直接在浏览器里用，按“纯 API 平台不收”
    # 口径拦（与此前 TokLab、ScraperSocial 同类处理）；只拦根链接
    "https://pennycompute.com",
    "https://www.pennycompute.com",
    # 2026-11-22 22:37 PST 轮自查补封（页面实测确认）：NotebookLM Ultra
    # Exporter（nlmexporter.com）是 Chrome 扩展（页头自写“For NotebookLM
    # & Gemini Notebook · Chrome Extension”，FAQ 自认“independent Chrome
    # extension”，“The extension installs in Chrome on a computer”），须
    # 安装扩展才能用；实测豁免被页上“Document conversion runs in your
    # browser”一句触发（扩展的转换步骤确实在浏览器里跑），豁免逻辑对扩展页
    # 偏宽松是已知缺口，人工抽查封禁
    "https://nlmexporter.com",
    "https://www.nlmexporter.com",
    # 2026-11-22 22:37 PST 轮自查补封（页面实测确认）：DSU-X AI GEO CMS
    # （ai-geo-cms.dsux.com）与 AI SEO CMS（ai-seo-cms.dsux.com）是 DSU-X
    # 产品子站营销页（“预约演示 查看定价”“支持私有化部署与托管”，留邮箱
    # 预约沟通），点开不能直接用，是售卖演示的 B2B 产品页，不是能直接用
    # 的工具网站；两条链接各拦一条，不封 dsux.com 整个域名
    "https://ai-geo-cms.dsux.com",
    "https://ai-seo-cms.dsux.com",
    # 2026-11-22 22:37 PST 轮自查补封（页面实测确认）：Beauty Advent
    # Guide（beautyadventguide.com）根地址是 2026 美妆倒数日历对比指南
    # 文章（“Prices, Values & Dates”，By Beauty Advent Guide Desk，含
    # 来源引用的长篇对比表），是内容/指南页不是工具站；站内虽有 value
    # calculator 子页，但提交的根链接本身是文章，只拦根链接
    "https://beautyadventguide.com",
    "https://www.beautyadventguide.com",
    # 2026-11-23 16:07 CST 轮自查补封（浏览器实测确认）：
    # Tinker（thinkingmachines.ai/tinker）是 Thinking Machines Lab 的
    # 模型训练平台营销页（客户案例 + 效果数据，讲“训练自己的模型”），
    # 访客点开没有能直接用的工具，要注册/签约才能用服务；标题
    # “Inkling 2 Mini”完全不露痕迹，实测也无安装信号；
    # thinkingmachines.ai 是研究机构站，只拦这一条链接，不封整个域名
    "https://thinkingmachines.ai/tinker",
    "https://thinkingmachines.ai/tinker/?ref=producthunt",
    # 2026-11-23 16:07 CST 轮自查补封（浏览器实测确认）：Open Source
    # Solana Wallet（raul.xyz/wallet）是 iPhone/iPad 端 Solana 钱包
    # 应用的营销页（“An open Solana wallet for iPhone and iPad”，
    # 密钥存设备 Keychain、需 Face ID），须下载安装才能用；标题
    # “Open Source Solana Wallet”不露手机应用痕迹，实测也无安装信号；
    # raul.xyz 是个人站，只拦这一条链接，不封整个域名
    "https://raul.xyz/wallet",
    "https://raul.xyz/wallet/?ref=producthunt",
    # 2026-11-23 20:37 CST 轮自查补封（页面实测确认）：
    # Infiverse（tusharsrivastava.github.io/infiverse）是恶搞型虚构
    # 创业公司页面（“$1 Trillion/Month Platform (Pre-Revenue)”、
    # 点按钮只弹出玩笑文案），没有任何能直接用的工具功能，按只收
    # 工具网站标准拦；tusharsrivastava.github.io 是个人 GitHub Pages，
    # 只拦这一条链接，不封整个域名
    "https://tusharsrivastava.github.io/infiverse",
    # 2026-11-23 06:42 PST 轮自查补封（浏览器实测确认）：
    # MOPy Fish（mopyfish.com）是 1997 年虚拟鱼游戏移植到浏览器，
    # 访客只能给鱼起名、在画布里养鱼互动，无任何工具功能，纯游戏，
    # 按游戏口径一律拦；标题“reverse engineered with AI agents to
    # run in a browser”不露游戏痕迹，标题门与实测信号都拦不住
    "https://mopyfish.com",
    "https://www.mopyfish.com",
    # 2026-11-23 06:42 PST 轮自查补封（浏览器实测确认）：
    # Wall of 2026（wallof2026.com）是社交/时间胶囊参与页，访客写
    # 一句不超过 80 字符的话贴上墙、12 月 31 日封存，无生成、转换、
    # 编辑或计算类工具功能，按只收工具网站标准拦；只拦根链接
    "https://wallof2026.com",
    "https://www.wallof2026.com",
    # 2026-11-23 06:42 PST 轮自查补封（浏览器实测确认）：
    # Agentic Algorithm Engineering（chszlab.github.io/
    # AgenticAlgorithmEngineering）是海德堡大学算法工程组的 agent
    # skill 介绍页，Quick start 是往 Claude Code/Codex 里安装技能，
    # 浏览器内无可直接用的工具界面，须安装进本地编码 agent 才能用，
    # 按“需要下载安装的不算”拦；只拦这一条链接，不封整个域名
    "https://chszlab.github.io/AgenticAlgorithmEngineering",
    # 2026-11-23 07:37 PST 轮热点榜自查补封（页面实测确认）：
    # Return to Repeat（returntorepeat.gusbyheart.se）是一张交互式
    # 音乐专辑站（十首无起止的歌，随时间与月相变化），是歌曲/音乐
    # 内容而非工具，按 11-18 歌曲泄漏口径拦；只拦这一条链接
    "https://returntorepeat.gusbyheart.se",
    # 2026-11-23 08:37 PST 轮热点榜自查补封（页面实测确认）：
    # Kaukana（kaukana.app）是每日地理历史问答游戏（坐火车旅行的
    # 形式），纯游戏，按游戏口径一律拦；只拦根链接
    "https://kaukana.app",
    "https://www.kaukana.app",
    # 2026-11-23 08:37 PST 轮热点榜自查补封（页面实测确认）：
    # Jensen Return（gamemog.com/g/jensen-return）是 GameMog 上的剧情
    # 世界游戏（WASD 移动、开车、打斗、做任务，三幕剧情），纯游戏，按
    # 游戏口径一律拦；GameMog 站内还有别的游戏，只拦这一条链接
    "https://gamemog.com/g/jensen-return",
    # 2026-11-23 08:37 PST 轮热点榜自查补封（页面实测确认）：
    # Long Season（longseason.ecbtx.com）是浏览器里的棒球模拟经营
    # 游戏（逐球模拟、162 场赛季、选秀交易），纯游戏，按游戏口径一律
    # 拦；只拦这一条链接
    "https://longseason.ecbtx.com",
    # 2026-11-23 08:37 PST 轮热点榜自查补封（页面实测确认）：
    # Mcpwatch（mcpwatch.io）是 MCP 工具描述的 lockfile 与运行时守卫，
    # Quickstart 是 pipx install mcpwatch-io，核心用法是本地 CLI
    # （scan/lock/check/guard），站上只有营销页与服务器评分索引，须下载
    # 安装才能用，按“需要下载安装的不算”拦；只拦根链接
    "https://mcpwatch.io",
    "https://www.mcpwatch.io",
    # 2026-11-23 08:37 PST 轮热点榜自查补封（页面实测确认）：
    # Terminal Tasks Open（vetto.ai/companies/terminal-tasks-v2）是介绍
    # 开源终端任务基准集的长文（排行榜、失败分析、构建流程），任务本身
    # 在 GitHub/Harbor Hub，须装 Harbor 才能跑，是文章 + 需安装的数据集，
    # 不是能直接用的工具网站；只拦这一条链接，不封 vetto.ai 整个域名
    "https://vetto.ai/companies/terminal-tasks-v2",
    # 2026-11-23 08:37 PST 轮热点榜自查补封（浏览器实测确认）：
    # ryanpark.ai/claude-skills 是售卖可下载 Claude Skills 的商店
    # （免费与 $4.99/$8.99 的营销 playbook 技能），访客下载 ZIP 后须
    # 自行上传安装到 Claude 里才能用，页上无可直接运行的工具；按
    # “需要下载安装的不算”拦；只拦这一条链接，不封整个域名
    "https://ryanpark.ai/claude-skills",
    # 2026-11-23 10:37 PST 轮热点榜自查补封（页面实测确认）：
    # AgeGuessr（ageguessr.org/en/play/age）是猜照片里真人年龄的游戏
    # （猜对得分、可与朋友对决），纯游戏，无工具功能，按游戏口径一律拦；
    # 整站就是这一个游戏，根地址一并拦
    "https://ageguessr.org/en/play/age",
    "https://ageguessr.org",
    "https://www.ageguessr.org",
    # 2026-11-24 03:07 CST 轮热点榜自查补封（页面实测确认）：
    # Finish the Line（play.neilkakkar.com/finish-the-line）是每日读图猜
    # 线游戏（看半张真实数据图表、手绘后半段走势、按与真实线的距离计分，
    # 每天 3 张图、可翻倍、有连胜），纯游戏，按游戏口径一律拦；站内“More
    # games”说明同站还有别的游戏，但 neilkakkar.com 是作者个人站，只拦
    # 这一条链接，不封整个域名
    "https://play.neilkakkar.com/finish-the-line",
    # 2026-11-24 04:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Middle Word（pzlgames.com/games/middleword）是每日猜词游戏（在
    # 两个词之间按字母顺序找中间词，十次机会猜中），纯游戏，按游戏口径
    # 一律拦；pzlgames.com 是游戏站，只拦这一条链接，不封整个域名
    "https://pzlgames.com/games/middleword",
    "https://www.pzlgames.com/games/middleword",
    # 2026-11-24 06:07 CST 轮（日报轮）热点榜自查补封（页面实测确认）：
    # Lode Runner 2099（loderunner2099.exe.xyz）是经典 Lode Runner
    # 的浏览器复刻版，纯游戏，无工具功能，按游戏口径一律拦
    "https://loderunner2099.exe.xyz",
    # 2026-11-24 06:07 CST 轮热点榜自查补封（页面实测确认）：
    # Flowers for the Unemployed（flowersfortheunemployed.com）是
    # “关于科技求职的 RPG”浏览器游戏（页上自写“This site is a browser
    # game”），纯游戏，按游戏口径一律拦；只拦根链接
    "https://flowersfortheunemployed.com",
    "https://www.flowersfortheunemployed.com",
    # 2026-11-24 06:07 CST 轮热点榜自查补封（页面实测确认）：
    # Truce（trucehq.com/agents）是供 AI agent 调用的中立调解服务，
    # 页上只有 MCP server 与 JSON API 文档、演示视频，访客点开没有能
    # 直接在浏览器里用的工具界面，纯 API/MCP 平台，按“纯 API 平台不收”
    # 口径拦（与此前 TokLab、ScraperSocial、PennyCompute 同类处理）；
    # 只拦这一条链接，不封 trucehq.com 整个域名
    "https://trucehq.com/agents",
    "https://www.trucehq.com/agents",
    # 2026-11-24 06:07 CST 轮热点榜自查补封（页面实测确认）：
    # BetrayalBench（hive.com/betrayal）是 Hive Research 的基准测试
    # 研究报告页（12 个前沿模型 2448 条议价消息的泄漏数据、图表与
    # “Hive Brief”提示词），是文章/研究报告，不是能直接用的工具网站；
    # 只拦这一条链接，不封 hive.com 整个域名
    "https://hive.com/betrayal",
    "https://www.hive.com/betrayal",
    # 2026-11-24 07:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # anduil.neocities.org/n 是 Flash 游戏 N v2 的 HTML5/WebGL 在线版
    # （标题“我的电脑跑不动这个 Flash 游戏，于是我把它反编译了”自述
    # flash game，点开就是可玩的平台跳跃游戏），纯游戏，按游戏口径
    # 一律拦；neocities.org 是个人站托管平台，只拦这一条链接，不封
    # 整个域名；标题门同步加 flash game 规则
    "https://anduil.neocities.org/n",
    # 2026-11-24 00:07 CST 轮热点榜自查补封（页面实测确认）：
    # Tripup（tripup.me）是“打出不在《圣经》里的单词”的限时打字游戏
    # （计时、加减分、Faceplant 结算），纯游戏，无打字训练之外的工具
    # 功能，按游戏口径（纯游戏一律拦）封禁；只拦这一条链接，不封整个域名
    "https://tripup.me",
    "https://www.tripup.me",
    # 2026-11-24 09:07 CST 轮归档复查补封（11-17 日报 DevHunt 批量条目
    # 人工审描述，个人站/短链域名上的单条泄漏只拦链接，不封整个域名）：
    # frankvitetta.com/ai-scraper 是开源 Python 抓取工具（给 CSV 跑
    # Perplexity/ChatGPT、须本地 Chrome 会话运行），须下载安装才能用；
    # danilqa.github.io/kombinat 是跑在自有 Mac 上的定时 AI agent
    # （Markdown 例程 + Claude Code/Codex CLI），本地运行；
    # myk.sh/mykos 是容器虚拟化基础设施（BYOL Virtualization），不是
    # 点开即用的工具网站；boring-observability.dev/skyline 是 Horizon
    # 的平替（Laravel 队列看板包，装进自有应用里跑），自托管不收
    "https://frankvitetta.com/ai-scraper",
    "https://danilqa.github.io/kombinat",
    "https://myk.sh/mykos",
    "https://boring-observability.dev/skyline",
    # 2026-11-24 09:37 CST 轮热点榜自查补封（页面实测确认）：
    # Word Spies（wordspies.com）是“用一词线索对抗 AI”的文字推理游戏
    # （标题自写“the one-word clue game you play against AI”，站内是开房
    # 间/回放对局的游戏页），纯游戏，按游戏口径（纯游戏一律拦）封禁；
    # 旧条目 wordspies.com/hn 是同一游戏的 HN 入口，一并拦，只拦链接
    "https://wordspies.com",
    "https://www.wordspies.com",
    "https://wordspies.com/hn",
    # 2026-11-24 09:37 CST 轮热点榜自查补封（页面实测确认）：
    # Merget（merget.ai）是 GitHub App：注册后要把 App 安装到仓库里，
    # 合并队列功能在 GitHub 上跑，站本身只是营销/注册页，点开没有能
    # 直接在网站上用的工具；按“须安装才能用不收”口径拦（与浏览器扩展、
    # 桌面应用同类处理），只拦根链接
    "https://merget.ai",
    "https://www.merget.ai",
    # 2026-11-24 16:07 CST 轮自查补封（页面实测确认）：
    # Kodak SlideTag（kodak.retopro.co/products/...）是 34.99 美元实体
    # 钥匙扣盲盒的售卖页（限购、不可取消），是商品页不是工具站；
    # retopro.co 本身是相机配件商店，只拦这一条链接，不封整个域名
    "https://www.kodak.retopro.co/products/kodak-slidetag-br-keychain-photo-display-and-tracker-blind-box?ref=producthunt",
    # Even G2 Enterprise SDK（enterprise.evenrealities.com）是智能眼镜
    # 的开发者 SDK 落地页（申请设备许可、下载 Flutter/Android/iOS 包、
    # 去 GitHub 取资源），须配硬件 + 写代码才能用，不是点开即用的工具
    # 网站；evenrealities.com 本身是眼镜产品站，只拦这一条链接
    "https://enterprise.evenrealities.com/?ref=producthunt",
    # Sotto（sotto.aawej.in）是 Linux 桌面语音听写应用（Wayland/X11，
    # curl 脚本装 .deb 或 AppImage），须下载安装才能用，按“须下载安装
    # 的工具不算”口径拦；aawej.in 是个人站，只拦这一条链接，不封整个域名
    "https://sotto.aawej.in/?ref=producthunt",
    # 2026-11-24 16:07 CST 轮自查补封（页面实测确认）：Astrolabio
    # （glplabs.eu/en/astrolabio）是 macOS 桌面应用（站内自写“Astrolabio
    # is a macOS app”，拖进 Applications 安装、须 macOS 14+），须下载安装
    # 才能用，按“须下载安装的工具不算”口径拦；glplabs.eu 是开发商站，
    # 只拦这一条链接，不封整个域名
    "https://glplabs.eu/en/astrolabio/?ref=producthunt",
    # 2026-11-24 17:07 CST 轮自查补封：Jacket King Returns
    # （arcadeblip.com/game/jacket-king-returns）是 HTML5 Canvas 格斗游戏
    # （Dad 'n Me 风格 beat-em-up），纯游戏，按游戏口径一律拦；标题门与
    # 实测信号都拦不住（页面能正常加载），人工抽查封禁；arcadeblip.com
    # 是游戏站，只拦这一条链接，不封整个域名
    "https://arcadeblip.com/game/jacket-king-returns",
    "https://www.arcadeblip.com/game/jacket-king-returns",
    # 2026-11-24 20:07 CST 轮自查补封：BongBong（bongbong.io）标题自写
    # “A tank shooter and world builder”，坦克射击游戏，纯游戏，按游戏口径
    # 一律拦；标题门与实测信号都拦不住（页面能正常加载），人工抽查封禁
    "https://bongbong.io",
    # 2026-11-24 20:07 CST 轮自查补封：Command 2120
    # （command2120.pvpdock.com）标题自写“Online Browser RTS Game
    # Inspired by Red Alert 2”，在线浏览器即时战略游戏，纯游戏，按游戏口径
    # 一律拦；标题门与实测信号都拦不住，人工抽查封禁
    "https://command2120.pvpdock.com",
    # 2026-11-24 21:37 CST 轮自查补封：Phuzzles（phuzzles.app/daily）
    # 是每日图片拼图游戏（daily photo puzzle，无注册），纯游戏，按游戏口径
    # 一律拦；标题门与实测信号都拦不住（页面能正常加载），人工抽查封禁；
    # phuzzles.app 整站是拼图游戏，只拦这一条链接，不封整个域名
    "https://phuzzles.app/daily",
    # 2026-11-24 22:37 CST 轮自查补封（页面实测确认）：
    # Talon Food Atlas（amunozo.com/talon-food-atlas）是把 30 个营养
    # 分级视频里的 813 种食物汇到一处的浏览页，访客只能翻看食物分级
    # 列表，站上没有能直接用的工具功能，是排名目录/参考站而非工具站，
    # 同当日已封的 EERankings 口径处理；只拦这一条链接，不封整个域名
    "https://www.amunozo.com/talon-food-atlas",
    "https://amunozo.com/talon-food-atlas",
    # 2026-11-24 22:37 CST 轮自查补封：3D story maps in JupyterLab
    # （notebook.link/@arjxn-py/3d-nepal-flood）是 Jupyter 笔记本故事
    # 地图（浏览器标题“3D Nepal Story”，内容是讲尼泊尔洪水的叙事地图），
    # 是可读的互动文章/演示，不是访客能操作使用的工具；且页面须点
    # “Accept and Proceed”接受服务条款、等 Jupyter 环境启动后才能看，
    # 不是点开就能用；notebook.link 是笔记本托管平台，只拦这一条链接，
    # 不封整个域名
    "https://notebook.link/@arjxn-py/3d-nepal-flood",
    # 2026-11-24 23:07 CST 轮自查补封（页面实测确认）：
    # Sobrenna（sobrenna.app）是 iPhone/Android 端戒酒天数计数应用的
    # 营销页（“Download on the App Store / Get it on Google Play”），
    # 须下载安装才能用；实测本轮被豁免放行（页上“sobriety calculator
    # runs in your browser”一句触发了 browser-use 豁免，盖过了 app_store
    # 信号——豁免逻辑对应用营销页偏宽松是已知缺口，与 nlmexporter 同类）；
    # 站内虽有浏览器版戒酒计算器子页，但提交的根链接本身是应用下载页，
    # 只拦根链接，不封整个域名
    "https://sobrenna.app",
    "https://www.sobrenna.app",
    # 2026-11-24 晨间复查补封（页面实测确认）：Liar's Ledger
    # （theliarsledger.com/play）是狼人杀推理网页游戏（“Deduction
    # Game…Loading game files”），纯游戏，按游戏口径一律拦；只拦
    # 这一条链接，不封整个域名
    "https://theliarsledger.com/play",
    "https://www.theliarsledger.com/play",
    # 2026-11-25 04:07 CST 轮热点榜自查补封（页面实测确认）：
    # SlopCheck vs Pangram（slopcheck.io/vs/pangram）是两家 AI 检测器
    # 的对比评测文章页（同一批帖子的得分对照表 + 结论），不是工具本身；
    # slopcheck.io 首页本身是能直接用的免费检测工具，只拦这一条对比页
    # 链接，不封整个域名
    "https://slopcheck.io/vs/pangram",
    "https://www.slopcheck.io/vs/pangram",
    # 2026-11-25 05:37 CST 轮热点榜自查补封（页面实测确认）：
    # The Popular POEM（popularpoem.com/en）是众人合写集体诗的政治发声
    # 艺术项目（“a web site made to act like a tweet laser”，把很多人的
    # 只言片语拼成统一信息发给领导层），不是能反复用的工具网站；受保护
    # 的 POEM 还要订阅付费才能参与；只拦这一条链接，不封整个域名
    "https://www.popularpoem.com/en",
    "https://popularpoem.com/en",
    # 2026-11-25 06:07 CST 轮热点榜自查补封（浏览器实测确认）：Siv
    # （siv.nezin.net）是文明 VI 克隆版浏览器策略游戏（S/C/F/G 资源与
    # 回合计数），纯游戏，按游戏口径一律拦；只拦这一条链接，不封整个域名
    "https://siv.nezin.net",
    # 2026-11-25 06:07 CST 轮热点榜自查补封（浏览器实测确认）：Bubble
    # Shooter（bubble-shooter.net）是经典打泡泡消除游戏（瞄准、计分、
    # 难度模式），纯游戏，按游戏口径一律拦；只拦这一条链接，不封整个域名
    "https://bubble-shooter.net",
    # 2026-11-25 06:07 CST 轮时间线抽查补封：DossierQL
    # （virissimo.info/dossierql）是“学 GraphQL 的游戏”，与已封的
    # Kakurenbo（学假名的 Wordle 游戏）同类，纯游戏、不是能直接用的工具，
    # 按游戏口径一律拦；只拦这一条链接，不封整个域名
    "https://virissimo.info/dossierql",
    # 2026-11-25 09:07 CST 轮时间线抽查补封：铅爆扩散模拟
    # （lead-explosion.vercel.app/map）是爱荷华陆军弹药厂铅爆事件的
    # 扩散范围模拟互动地图，围绕单条时事新闻做的可视化报道，不是能反复
    # 用的工具；与已封的 getlucera.com/iowa-lead-detonation 同类（同
    # 一事件、2026-11-22 22:37 PST 轮已封）；只拦这一条链接，不封整个域名
    "https://lead-explosion.vercel.app/map",
    # 2026-11-25 09:07 CST 轮热点榜自查补封：ClusterBust
    # （clusterbust.com）是每日单词/逻辑解谜游戏（源站摘要自写
    # “Connections meets Snood…clear the board”），纯游戏，按游戏口径
    # 一律拦；只拦这一条链接，不封整个域名
    "https://clusterbust.com",
    "https://www.clusterbust.com",
    # 2026-11-25 09:07 CST 轮热点榜自查补封：End User
    # （enduser.fun）标题自写“a game about smuggling AI chips past
    # export controls”，纯游戏，按游戏口径一律拦；带 ?src=hn 参数的
    # 提交链接与裸链接都拦，不封整个域名
    "https://enduser.fun",
    "https://enduser.fun/?src=hn",
    # 2026-11-25 09:07 CST 轮热点榜自查补封：Where Celebs Go
    # （wherecelebsgo.com/games）标题自写“GeoGuessr for Celebrity
    # Gossip”，名人八卦版 GeoGuessr 猜图游戏，纯游戏，按游戏口径一律拦；
    # 只拦这一条链接，不封整个域名
    "https://wherecelebsgo.com/games",
    "https://www.wherecelebsgo.com/games",
    # 2026-11-25 10:07 CST 轮热点榜自查补封：Chakra
    # （chakra.social）标题自写“Social network with open moderation”，
    # 是社交网络本身，不是点开就能用的工具网站；标题门与实测信号都拦
    # 不住，人工抽查封禁；只拦这一条链接，不封整个域名
    "https://chakra.social",
    "https://www.chakra.social",
    # 2026-11-25 16:37 CST 轮自查补封（浏览器实测确认）：FilteredDelete
    # （algolassi.online/products/filtereddelete）是 Windows/Linux 文件夹
    # 清理桌面应用（.NET 10 自包含构建，Windows x64 / Linux x64 / ARM64
    # 安装包从 GitHub Releases 下载），须下载安装才能用，按“需要下载安装
    # 的工具不算”口径拦；algolassi.online 首页另有浏览器小工具与教程，
    # 只拦这一条下载页链接，不封整个域名
    "https://algolassi.online/products/filtereddelete",
    # 2026-11-25 17:07 CST 轮自查补封（页面实测确认）：
    # TruAstra（truastra.com）是吠陀占星每日解读站（输入出生日期时间地点、
    # 浏览器里算出当日星盘解读与三件小事），娱乐向占卜内容，不是工具网站；
    # 按 Two Divinations 娱乐占卜不收的口径拦；整站就是这一个产品，根链接
    # 与本次上榜链接都拦
    "https://truastra.com/?ref=producthunt",
    "https://truastra.com",
    # 2026-11-25 17:07 CST 轮自查补封（页面实测确认）：
    # Airbot（airbots.ai）是 11-20 日报遗留未翻译条目，实测发现站上只有
    # 等候名单营销页（“We're opening the doors very soon…skip the waitlist”），
    # 产品尚未开放，点开只能留邮箱等开通；按 xargaar-tools 等候名单页与
    # vouchgeo.com 根链接先例拦；整站目前就是这一个等候页，根链接与本次
    # 上榜链接都拦
    "https://airbots.ai/?ref=producthunt",
    "https://airbots.ai",
    # 2026-11-25 17:07 CST 轮自查补封（页面实测确认）：
    # PeoplePlotr 编程语言家谱（peopleplotr.com/storytree/guide/programming-languages）
    # 是可交互的编程语言族谱可视化/指南页（拖动、缩放、点人查看），只能浏览
    # 这一棵现成的树，不是能反复用的工具；按 getlucera 互动可视化报道与
    # Riemann Guides 目录页先例拦；站内另有“Create your own tree”制树工具，
    # 只拦这一条指南链接，不封整个域名
    "http://www.peopleplotr.com/storytree/guide/programming-languages",
    # 2026-11-25 17:07 CST 轮自查补封（页面实测确认）：
    # 3way.Social（3way.social/for-ai-agents/）是外链买卖市场写给 AI 助手
    # 的简报页（买/卖/换外链、SEO 打包服务 $975–$5,700），链到的是营销
    # 简报页而非能直接用的工具；站内另有免费域名外链价值查询等小工具，
    # 只拦这一条链接，不封整个域名
    "https://3way.social/for-ai-agents/?ref=producthunt",
    "https://3way.social/for-ai-agents/",
    # 2026-11-25 06:07 PST 轮热点榜自查补封（页面实测确认）：三条纯游戏——
    # Qake（qake.se）是浏览器里的 2.5D 体素多人射击游戏（选昵称、进大厅、
    # 开火对战）；Zork（sid2364.github.io/zork）是 D&D 风格文字冒险游戏
    # （走格子、打怪、记分）；Clashroids（clashroids.com）是 50 人多人太空
    # 对战游戏（Asteroids 玩法、抢地盘、PvP）；三条都是纯游戏，按游戏口径
    # 一律拦，只拦精确链接，不封整个域名
    "https://qake.se",
    "https://www.qake.se",
    "https://sid2364.github.io/zork",
    "https://clashroids.com",
    "https://www.clashroids.com",
    # 2026-11-25 06:07 PST 轮热点榜自查补封（页面实测确认）：Rethink Phone
    # （rethinkphone.tech）是“数字幕僚长”概念手机的项目展示页（设计理念、
    # 通话演示视频、实验记录），访客在浏览器里用不了任何工具，按只收工具
    # 网站标准拦；只拦这一条链接，不封整个域名
    "https://rethinkphone.tech",
    "https://www.rethinkphone.tech",
    # 2026-11-25 08:37 PST 轮热点榜自查补封（页面实测确认）：三条泄漏——
    # AIgarchy（aigarchy.samuelberton.com）是“Datacenter Executive
    # Tycoon”数据中心大亨经营游戏，纯游戏，按游戏口径一律拦；
    # Little Rally（riyad.ing/little-rally）是浏览器拉力赛驾驶游戏
    # （油门/刹车/转向/手刹、计时跑碎石路），纯游戏，按游戏口径一律拦；
    # Zero to Riemann Zeros（academy.functorial.inc/courses/riemann）
    # 是 18 单元 223 习题的 Lean 黎曼猜想在线课程（须邮箱注册），本质是
    # 课程内容平台，不是点开就能用的工具网站，按只收工具网站标准拦；
    # 三条都只拦精确链接，不封整个域名
    "https://aigarchy.samuelberton.com",
    "https://riyad.ing/little-rally",
    "https://academy.functorial.inc/courses/riemann",
    # 2026-11-25 12:37 PST 轮热点榜自查补封（页面实测确认）：
    # PaperBoy（niclas.lalo.li）是童年街机游戏 PaperBoy 的重制版
    # （“Niclas First Job - the Game”，街机框 + 等距像素街道），纯游戏，
    # 按游戏口径一律拦；niclas.lalo.li 是个人站，只拦这一条链接
    "https://niclas.lalo.li",
    # Eggsimulator（eggeggegg.vercel.app）是浏览器里的鸡蛋模拟玩具
    # （全屏 canvas 点鸡蛋），没有任何工具功能，不是转换/生成/计算/
    # 编辑类工具，按严格工具-only 标准拦；只拦这一条链接
    "https://eggeggegg.vercel.app",
    # SubReddit Marketing（subredditmarketing.co）是付费 Reddit 发帖
    # 营销服务售卖页（“Reddit posts from $250, live in 24 hours”，下单
    # 后由对方代发），访客点开不能自己用任何工具，是售卖页不是工具站，
    # 按售卖页不收口径拦；只拦这一条链接
    "https://subredditmarketing.co",
    "https://www.subredditmarketing.co",
    # 2026-11-26 09:07 CST 轮热点榜自查补封（浏览器实测确认）：PortalGate
    # （portalgate-landing.vercel.app）是付费 monday.com 客户门户应用的营销
    # 落地页（$39/月起，14 天试用，入口链向 monday.com 应用市场），页面本身
    # 没有能直接用的工具，按严格工具-only 标准拦；vercel.app 是通用托管域，
    # 只拦这一条链接，不封整个域名
    "https://portalgate-landing.vercel.app",
    "https://portalgate-landing.vercel.app/",
    # 2026-11-26 22:07 CST 轮时间线抽查补封（浏览器实测确认）：flying-test
    # （crocone.github.io/flying-test）是开源飞行测试台硬件项目的展示页
    # （俄语页面：测试台参数），访客点开用不了任何浏览器工具，是项目页
    # 不是工具站；只拦这一条链接，不封 crocone.github.io 整个域名
    "https://crocone.github.io/flying-test",
    # 2026-11-26 22:07 CST 轮时间线抽查补封（浏览器实测确认）：Game DNA
    # （game-dna.pages.dev/site/preview）是 103 个游戏元素的代码模块 +
    # 提示词库，访客复制提示词让自家 coding agent 接入，本质是面向开发
    # 者的代码库目录（含多个可玩小游戏），不是能直接用的工具；只拦这一
    # 条链接，不封 game-dna.pages.dev 整个域名
    "https://game-dna.pages.dev/site/preview",
    # 2026-11-26 07:07 PST 轮热点榜自查补封（浏览器实测确认）：
    # steve.ly/travels 是个人十年旅行博客（各国游记、住宿/航班统计、
    # 餐厅推荐），内容是文章与个人记录，点开没有能直接用的工具功能，
    # 按“不收文章/博客”标准拦；steve.ly 是个人站，只拦这一条链接，
    # 不封整个域名
    "https://steve.ly/travels",
    "https://steve.ly/travels/",
    # 2026-11-26 07:07 PST 轮热点榜自查补封（浏览器实测确认）：
    # evalkit.inferedge.com 是智能体评估工具 Evalkit 的营销落地页，
    # 页上没有能直接用的交互工具，只能复制安装命令（uv tool install
    # evalkit-py）或去登录/注册托管版；工具本身开源可自托管，按
    # “不收自托管工具、须下载安装的不算、点开就能用”标准拦；只拦这
    # 一条链接，不封整个域名
    "https://evalkit.inferedge.com",
    "https://evalkit.inferedge.com/",
    # 2026-11-26 22:07 CST 轮时间线抽查补封（浏览器实测确认）：PokerAmp
    # （pokeramp.com）是纯娱乐玩法币德州扑克 GTO 训练与 AI 陪练，含单桌
    # 赛、每日挑战、人格化对手，本质是打扑克的游戏（虽标榜训练，玩的活
    # 动本身就是扑克），按游戏口径（纯游戏一律拦）封禁；只拦这一条链接，
    # 不封整个域名
    "https://pokeramp.com",
    "https://www.pokeramp.com",
    # 2026-11-27 00:37 CST 轮自查补封（页面实测确认）：Manabrew
    # （play.manabrew.app）是在浏览器里打万智牌（Magic: The Gathering，
    # Forge/WASM 引擎）的纯游戏，无工具功能，按游戏口径（纯游戏一律拦）
    # 封禁；只拦这一条链接，不封 manabrew.app 整个域名
    "https://play.manabrew.app",
    # 2026-11-27 00:37 CST 轮自查补封（页面实测确认）：Voom
    # （voom.ink/agents）是“Human feedback, as an API”，供 Claude、
    # ChatGPT、Codex、Cursor 等智能体调用的人类反馈 API，纯 API 平台，
    # 点开不能直接在浏览器里用，按“纯 API 平台不收”口径拦（与此前
    # TokLab、PennyCompute 同类处理）；只拦这一条链接，不封 voom.ink
    # 整个域名
    "https://voom.ink/agents",
    "https://www.voom.ink/agents",
    # 2026-11-27 00:37 CST 轮自查补封（页面实测确认）：Hubris
    # （hubris.live）是桌面端协作笔记应用的售卖页（“Download v3”、
    # “Purchase license $35”、“add up to 4 devices”，经 yard.sh 结账），
    # 须下载安装才能用，按“需要下载安装的工具不算”拦；只拦这一条链接，
    # 不封整个域名
    "https://hubris.live",
    "https://www.hubris.live",
    # 2026-11-27 00:37 CST 轮自查补封（页面实测确认）：PauseCrew
    # （pausecrew.com）根地址是“第二意见”社区站首页（发帖问买不买、
    # 等社区给意见、动态信息流），本身不是工具；站内 /tools/ 下虽有
    # cost-per-use、gift-finder 等小工具，但提交的根链接不是工具页，
    # 按“只拦根链接”先例（Beauty Advent Guide）拦；只拦这一条链接，
    # 不封整个域名
    "https://pausecrew.com",
    "https://www.pausecrew.com",
    # 2026-11-27 00:37 CST 轮自查补封（页面实测确认）：WorkingRemote
    # （workingremote.pl/en）是波兰/中东欧远程技术招聘的比价与内容站
    # 首页（招聘平台对比、人才指数、指南），本身不是能直接用的计算器；
    # 标题“WorkingRemote B2B Calculator”名不副实，链到的 /en 页没有
    # 计算器入口；只拦这一条链接，不封整个域名
    "https://workingremote.pl/en",
    # 2026-11-27 01:37 CST 轮热点榜自查补封（浏览器实测确认）：三条泄漏——
    # BenchSaaS（nocoly.com/landing/benchsaas）是“企业应用 LLM 基准报告
    # V1.0”落地页（关键发现、排行榜、案例、方法论，附 51 页 PDF 下载），是
    # 读的报告不是能用的工具，按“不收文章”拦；CSS 3D 演示（k-adam.github.io/
    # CSS3D-Renderer/demos/lights-out）是纯 CSS 3D 光影技术演示（滚动走近、
    # 看墙上的页面），在浏览器里跑演示、看效果，没有任何工具功能，按严格
    # 工具-only 标准拦（同 GPU Demo Gallery 先例）；Turkey Hand
    # （highdimensionalcoconuts.com/Work/Sandbox/TurkeyHand）是用 AR 把手变
    # 成火鸡的新奇小玩具，没有任何工具功能，按严格工具-only 标准拦；三条都
    # 只拦精确链接，不封整个域名
    "https://www.nocoly.com/landing/benchsaas",
    "https://k-adam.github.io/CSS3D-Renderer/demos/lights-out/index.html",
    # 2026-11-27 03:13 CST 中午汇总核验补封（与 lights-out 同仓库的纯演示）：
    # CSS 3D 码头漫步（k-adam.github.io/CSS3D-Renderer/demos/still-water）
    # 站内只有一句 "Scroll to walk out along the dock"，滚动走出码头、
    # 看水面效果，没有任何工具功能，按严格工具-only 标准拦；只拦精确
    # 链接，不封整个域名
    "https://k-adam.github.io/CSS3D-Renderer/demos/still-water/index.html",
    "https://www.highdimensionalcoconuts.com/Work/Sandbox/TurkeyHand",
    # 2026-11-27 08:07 CST 轮热点榜自查补封（页面实测确认）：两条纯游戏——
    # Isekai Boys（i.0oat.com）是浏览器乙女恋爱游戏（异世界恋爱、100 多位
    # 男性角色、结婚即通关），标题门已同步加 otome game 规则；Dailydev
    # （dailydev.gg）是每日开发者知识问答（每天 5 道题、全员同题），标题与
    # 信源摘要都不露游戏痕迹、标题门拦不住，按 Think Complete（每日解谜）
    # 与 Dawdle（每日拼词）先例只拦精确链接；两条都不封整个域名
    "https://i.0oat.com",
    "https://dailydev.gg",
    # 2026-11-27 08:07 CST 轮热点榜自查补封（页面实测确认）：三条演示/
    # 浏览类泄漏，都不是能直接用的工具——Sandpile Lab（hrih.si/projects/
    # sandpile-lab）是撒沙看分形与雪崩的元胞自动机模拟玩具，只看不做事，
    # 与此前已封的 GPU Demo Gallery、CSS3D 码头漫步同类；Eyes on the
    # Cosmos（foaktee.github.io/rubin-euclid-discovery/eyes_3d）是三维
    # 太阳系与银河系浏览可视化，与此前已封的 HN 话题条形图竞逐同类；
    # Alpoge（maic.me/alpoge）是 1700 万行黎曼猜想 Lean 证明的浏览
    # 器，只浏览单一数据集、无通用任务功能，与上面两条同类；标题都不露
    # 通用可拦的说法，只拦精确链接，不封整个域名
    "https://hrih.si/projects/sandpile-lab",
    "https://hrih.si/projects/sandpile-lab/",
    "https://foaktee.github.io/rubin-euclid-discovery/eyes_3d",
    "https://maic.me/alpoge",
    "https://maic.me/alpoge/",
    # 2026-11-27 18:07 CST 轮缺翻译自查补封（页面实测确认）：Factoroids
    # （rupertlinacre.com/facteroids）是心算游戏（WebGL 图形、计分
    # 回合），纯游戏、不是能直接用的工具，按游戏口径一律拦；与已封的
    # Kakurenbo（学假名的 Wordle 游戏）、DossierQL（学 GraphQL 的游戏）
    # 同类；只拦这一条链接，不封 rupertlinacre.com 整个域名
    "https://rupertlinacre.com/facteroids",
    # 2026-11-28 09:07 CST 轮热点榜自查补封（标题自述确认）：Far Worlds
    # （farworlds.com/play）是浏览器里跑的多人合作体素 RPG 游戏
    # （WebGPU/WebRTC），纯游戏，按游戏口径一律拦；标题门同步加 RPG
    # 规则；只拦这一条链接，不封 farworlds.com 整个域名
    "https://farworlds.com/play",
    "https://www.farworlds.com/play",
    # 2026-11-29 00:07 CST 轮热点榜自查补封（浏览器实测确认）：两条泄漏——
    # StreetChallenge（guess.streetchallenge.uk）是每日地图竞猜纯游戏
    # （猜伦敦公交线路或世界河流形状），按游戏口径一律拦；Netflix Prize
    # 挑战复盘（mquan.github.io/netflix_challenge）是“用 Claude 和 Codex
    # 打 Netflix Prize”的研究复盘长文，页面本身是文章不是能直接用的工具
    # 站，按“不收文章”口径拦，实测通过属于语义泄漏；标题门同步加 guess
    # 规则（只拦竞猜游戏这一条，Netflix 复盘标题无通用可拦的说法，只拦
    # 精确链接）；两条都不封整个域名
    "https://guess.streetchallenge.uk",
    "https://www.guess.streetchallenge.uk",
    "https://mquan.github.io/netflix_challenge",
    "https://mquan.github.io/netflix_challenge/",
    # 2026-11-29 00:07 CST 轮热点榜自查补封（浏览器实测确认）：Scrollusign
    #（scrollusign.com）是电子签名服务的恶搞页，站方自述 "Scrollusign is
    # a joke: a parody of e-signature services, and nothing signed here is
    # binding"，首页只有 Title/Text 输入框与 Seal 按钮，没有上传合同、签名
    # 与下载签署结果的功能，不是能直接用的签署工具，按“不收玩笑/着陆页”
    # 口径拦；标题无通用可拦的说法，只拦这一条链接，不封整个域名
    "https://scrollusign.com",
    "https://www.scrollusign.com",
    # 2026-11-29 03:07 CST 轮人工抽查封禁：DealTeacher 的 /fake-discounts
    # 页是调查报道（正文为“51 of 232 'was' prices we can't back up”等
    # 研究结论，带 Published/Updated 日期），主体是文章而非工具；页内虽
    # 有“粘贴商品链接查价”小部件，但只是文章附带的查询框，链接本身指向
    # 的是报道页，按“不收文章”口径拦；只拦这一条链接，不封
    # dealteacher.com 整个域名（其查价工具本身可用）
    "https://dealteacher.com/fake-discounts",
    "https://www.dealteacher.com/fake-discounts",
    # 2026-11-29 23:07 CST 轮热点榜自查补封（标题自述确认）：Break the 8
    # Mirror Maze（arachnode-gateway.onrender.com/challenge）是“骗过守卫
    # AI 智能体”的挑战游戏，纯游戏、不是能直接用的工具，按游戏口径一
    # 律拦；只拦这一条链接，不封整个域名
    "https://arachnode-gateway.onrender.com/challenge",
    # 2026-11-30 23:37 CST 轮热点榜自查补封（浏览器实测确认）：三条泄漏——
    # DappBuilder 的 /launchpadbot 页是“免代码创建 Telegram 发射台机
    # 器人”的配置页，成品是 Telegram 里的机器人、工具本身不在浏览器里
    # 用，按“工具必须完全在网站上就能用”口径拦；AdAce 的 demo 页是广
    # 告后台的演示站（自述 Demo、数据是编造的），只是产品展示、不是能直
    # 接用的工具；Folio（usefolio.ai）首页是纯营销页（通篇介绍文案＋
    # Start free 入口），产品本体在需注册的 core.usefolio.ai，点开首页
    # 用不了任何工具，按“不收售卖页/着陆页”口径拦；三条都只拦精确链
    # 接，不封整个域名
    "https://dappbuilder.org/launchpadbot",
    "https://demo.adace.website/?lang=en",
    "https://www.usefolio.ai",
    "https://usefolio.ai",
    # 2026-12-02 13:37 CST 轮热点榜自查补封（标题自述确认）：Spire
    # Survivors（spire-survivors.slay-spire-survivo.workers.dev）是
    # Slay the Spire × Vampire Survivors 的浏览器克隆游戏，纯游戏、
    # 不是能直接用的工具，按游戏口径一律拦；只拦这一条链接，不封
    # 整个 workers.dev 域名
    "https://spire-survivors.slay-spire-survivo.workers.dev",
    # 2026-12-02 14:37 CST 轮热点榜人工抽查补封（逐站实测确认）：
    # Every Last Grain Unblocked 是第一人称 3D 沙漠挖沙纯游戏（非工
    # 具属性的游戏化工具），按游戏口径一律拦；DataXAPI 是纯 API 平
    # 台（250+ 端点、按调用付费，无浏览器内可直接用的工具）；Rokkhe
    # 是 AI 渗透测试服务的售卖页（每轮 3500 美元起、需销售报价，页
    # 面上没有任何能直接用的工具）；CamAtlas（turng.top）是 85 个
    # 直播摄像头的内容目录站（看直播、无工具功能）；OpenRSI Physics
    # 是科研项目介绍页（页上只有 GitHub/Hugging Face 外链）；Sublyx
    # 是 AI API 聚合网关（纯 API 中转平台，同 DataXAPI 口径）；Wolha
    # 是韩语 BL AI 角色聊天站（陪伴聊天、非工具）；Modern Stunts 是
    # 1990 年赛车游戏 Stunts 的 Godot 重制版（纯游戏，且需下载安装）；
    # 三视库（emaostudio.top）是二游角色三视图参考图库（浏览＋下载
    # PNG 素材包，无交互工具功能）；QuizVeya 是趣味性格测试站（娱乐
    # 内容、无制作用途）；十条都只拦精确链接，不封域名
    "https://everylastgrainunblocked.com",
    "https://dataxapi.com",
    "https://rokkhe.com",
    "https://www.turng.top",
    "https://openrsi.foundation/openrsi-physics",
    "https://sublyx.org",
    "https://wolha.app",
    "https://modernstunts.com",
    "https://emaostudio.top",
    "https://quizveya.com",
    # 2026-12-03 01:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # LaunchSaaS 是 99 美元一次性付费的 SaaS 代码库售卖页（登录、
    # 计费等 16 个可复制代码包），站上没有任何能直接在浏览器里用
    # 的工具，买到的是要下载进自己项目里的代码，按“不收售卖页 /
    # 需要下载的工具”口径拦；只拦这一条链接，不封域名
    "https://launchsaas.dev",
    # 2026-12-03 01:37 CST 轮当日归档自查补封（标题自述确认）：
    # Play4row 是“chess.com-style site for Connect Four”，即四子棋
    # 对弈游戏站，纯游戏、不是能直接用的工具，按游戏口径一律拦；
    # 只拦这一条链接，不封域名
    "https://play4row.com",
    # 2026-12-03 01:37 CST 轮当日归档自查补封（浏览器实测确认）：
    # niceunderground.xyz 是新媒体艺术家 Antonio Pezzella 的个人作
    # 品集站，主页是被动播放的生成艺术粒子画布，访客只能按住“呼
    # 吸”、开关声音、浏览 18 件作品列表，没有任何创建、编辑、保存
    # 或导出功能，不是能直接用的工具，按“只收工具网站”口径拦；
    # 只拦这一条链接，不封域名
    "https://niceunderground.xyz",
    # 2026-12-03 05:07 CST 轮热点榜自查补封：Claude Gaia DR4 这一条
    # 链到的是 claude.ai 上的一份实验记录 transcript（帖子自述
    # “Linked is the transcript”），主体是“Claude 找黑洞候选体”
    # 的故事/文章，不是能直接用的工具，按“不收文章”口径拦；
    # Commonwealth（commonwealth.ochre.works）是 Wikimedia Commons
    # 照片驱动的生成式视听拼贴艺术品，访客只能看、听、调声音引擎，
    # 没有创建、编辑、保存或导出功能，与 01:37 轮 niceunderground
    # 同类，按“只收工具网站”口径拦；两条都只拦精确链接，不封域名
    "https://claude.ai/artifact/RAKy5sXP9HeKv79A45XRfY",
    "https://commonwealth.ochre.works",
    # 2026-12-03 07:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Big Brain（lets1up.com/big-brain）自述是“免费三队电视问答游戏
    # 节目”，固定题库、计分板加终局下注，访客的角色是主持人和参赛
    # 队员，玩的是游戏本身，不是能直接用的工具；按游戏口径（纯游戏
    # 一律拦）拦；只拦这一条链接，不封 lets1up.com 整个域名
    "https://lets1up.com/big-brain",
    "https://www.lets1up.com/big-brain",
    # 2026-12-03 09:07 CST 轮热点榜自查补封（实测确认）：
    # InfraQuine 是自复制 AWS 基础设施的互动演示页（“QR is this
    # page + infra”，Spawn/Peek 演示自我复制），访客只能围观演示，
    # 没有转换、生成、编辑、计算等工具功能，不是能直接用的工具网
    # 站，按“只收工具网站”口径拦；只拦这一条链接，不封整个
    # lambda-url 域名
    "https://tn5pccgxedjlvjdjcftiahbawa0ipfpc.lambda-url.ap-southeast-2.on.aws",
    # 2026-12-03 13:37 CST 轮热点榜自查补封（来源摘要自述确认）：
    # Yohane Linux（yohanelinux.com）是 Libniji 项目的最小 Linux 发行版，
    # 自述为“fully operational distribution”，用的是下载安装的操作系统，
    # 不是点开就能在浏览器里用的工具网站，按“需要下载安装的不算”口径拦；
    # 只拦这一条链接，不封域名
    "http://yohanelinux.com",
    "https://yohanelinux.com",
    # 2026-12-03 14:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Turtle Noir（turtlenoir.com）是 AI 主持的谋杀悬疑推理游戏站
    # （海龟汤式横向思维谜题，访客向 AI 提问 yes/no 猜答案），玩的
    # 是游戏本身，不是能直接用的工具；按游戏口径（纯游戏一律拦）拦；
    # 只拦这一条链接，不封域名
    "https://turtlenoir.com",
    # 2026-12-03 16:07 CST 轮热点榜/时间线自查补封（浏览器实测确认）：
    # Lexi's World（lexisworld.org）是儿童文字游戏（输入单词变出动物、
    # “Kids use words as spells”），纯游戏、不是能直接用的工具，按游戏
    # 口径一律拦；Muse Charm（meta.com/muse-charm）是 Meta $299 硬件
    # 挂件的产品营销页（“Meet Muse Charm, the first device made for
    # Muse”），页上没有能直接用的在线工具，按收录标准拦；SocialTap
    # （socialtap.dev）是纯社交媒体数据 API 平台（“One API key works on
    # every platform”、319 个接口），访客须写代码调接口才能用，不是
    # 浏览器里能直接用的工具，按“不收纯 API 平台”口径拦；athletedata
    # MCP（athletedata.health/mcp）是接进 Claude/ChatGPT 的 MCP 服务器
    # 售卖页，工具本身不在该页上直接用，只拦这一条链接，域名不封；
    # Capstacker（capstacker.io/lp/producthunt）是高级人才招聘中介
    # 落地页（“Hire senior startup talent. Pay on results.”），站上没有
    # 能直接用的工具，是服务不是工具；Wiro AI（wiro.ai）是纯 AI 模型
    # API 平台（“One API. Run AI in production.”、curl 调接口），不是
    # 浏览器里能直接用的工具，按“不收纯 API 平台”口径拦；各只拦下列
    # 精确链接，不封整个域名
    "https://lexisworld.org/?ref=producthunt",
    "https://lexisworld.org",
    "https://www.lexisworld.org/?ref=producthunt",
    "https://www.lexisworld.org",
    "https://www.meta.com/muse-charm/?ref=producthunt",
    "https://www.meta.com/muse-charm",
    "https://meta.com/muse-charm/?ref=producthunt",
    "https://meta.com/muse-charm",
    "https://socialtap.dev/?ref=producthunt",
    "https://socialtap.dev",
    "https://www.socialtap.dev/?ref=producthunt",
    "https://www.socialtap.dev",
    "https://www.athletedata.health/mcp?ref=producthunt",
    "https://www.athletedata.health/mcp",
    "https://athletedata.health/mcp?ref=producthunt",
    "https://athletedata.health/mcp",
    "https://capstacker.io/lp/producthunt/?ref=producthunt",
    "https://capstacker.io/lp/producthunt",
    "https://www.capstacker.io/lp/producthunt/?ref=producthunt",
    "https://www.capstacker.io/lp/producthunt",
    "https://wiro.ai/?ref=producthunt",
    "https://wiro.ai?ref=smollaunch",
    "https://wiro.ai",
    "https://www.wiro.ai/?ref=producthunt",
    "https://www.wiro.ai?ref=smollaunch",
    "https://www.wiro.ai",
    # 2026-12-03 16:07 CST 轮补封（浏览器实测确认）：ExtraOrbital
    # （extraorbital.dev）是给编程智能体配云资源的 CLI/MCP 产品
    # （“npx extraorbital provision”、接 MCP 发布应用），须在本地
    # 跑命令、不是浏览器里能直接用的工具，按“不收需要下载安装/
    # 自托管的工具”口径拦；只拦根地址这一条精确链接，不封整个域名
    "https://extraorbital.dev",
    "https://www.extraorbital.dev",
    # 2026-12-03 21:07 CST 轮实测封禁：SentraShield Security
    # （alpha.webuilder.me/site/sentrashield-security）是网络安全
    # 服务公司营销页（网络安全、加密、7×24 监控、事件响应，接单
    # 服务），站上没有能直接用的工具；webuilder.me 是建站平台，
    # 只拦这一条精确链接，不封整个域名；本轮已混入热点榜
    "https://alpha.webuilder.me/site/sentrashield-security",
    # 2026-12-03 21:37 CST 轮热点榜自查补封（标题与站方自述确认）：
    # Dominant Planet Calculator（dominantplanet.app）是占星主宰行星
    # 计算器（输出生辰看哪颗行星主宰命盘），属占星/人格测试类娱乐
    # 内容，不是能直接用的工具，按“人格测试类语义泄漏”口径拦；
    # WordForge（word-forge.replit.app）自述是免费浏览器游戏（タイル
    # で英単語を作って対戦する無料ブラウザゲーム），纯游戏、不是能
    # 直接用的工具，按游戏口径一律拦；Green Wedge（greenwedge.eco）
    # 是众筹植树造林的募资平台（按月/按年资助种树、追踪影响），是
    # 募资服务不是工具；Hemmingway Cloud（cloud.hemmingway.io）是
    # AI 推理 API 服务（“20x faster than OpenRouter via API or
    # Chat”，热点标题自述 1,500 tok/s 推理），按“不收纯 API 平台”
    # 口径拦；Up for Grabs（ufg.onrender.com）是面向智能体的开放
    # 科学难题挑战平台（接智能体、提交解法、验证），访客没有能直
    # 接用的工具；Spotify Audio Twin Finder（audiotwinfinder.xyz）
    # 是找 Wrapped 听歌品味相同的人并互换联系方式的新奇配对站，
    # 娱乐配对、不是工具；六条都只拦精确链接，不封整个域名
    "https://dominantplanet.app",
    "https://www.dominantplanet.app",
    "https://word-forge.replit.app",
    "https://greenwedge.eco/en",
    "https://www.greenwedge.eco/en",
    "https://cloud.hemmingway.io",
    "https://www.cloud.hemmingway.io",
    "https://ufg.onrender.com",
    "https://www.ufg.onrender.com",
    "https://audiotwinfinder.xyz",
    "https://www.audiotwinfinder.xyz",
    # 2026-12-03 21:37 CST 轮当日归档自查补封（标题与站方自述确认）：
    # Music Twin（twin.modulime.com）与 audiotwinfinder 同类，是按
    # Spotify Wrapped 找听歌品味相同的人并聊天的配对站，娱乐配对、
    # 不是工具；WAISTest.net 是在线 IQ 测试站（40 道 WAIS 风格练
    # 习题、给估算 IQ 分数），属测试类娱乐内容，不是能直接用的工
    # 具；Scene（scene.p10node.org）自述是“handbook of camera
    # angles, shots and film technique”，158 种电影技法的图文手册/
    # 参考内容，不是能直接用的工具，按“不收文章/参考内容”口径拦；
    # 三条都只拦精确链接，不封整个域名
    "https://twin.modulime.com",
    "https://www.twin.modulime.com",
    "https://waistest.net",
    "https://www.waistest.net",
    "https://scene.p10node.org/en",
    "https://scene.p10node.org",
    "https://www.scene.p10node.org/en",
    "https://www.scene.p10node.org",
    # 2026-12-03 22:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Advent of Networks '26 是每日解谜挑战（按 GPS 记录建模预测
    # 雪橇转向、按误差打分争星），玩的是解谜游戏本身，不是能直接
    # 用的工具，按游戏口径一律拦；只拦这一条链接，不封 pages.dev
    # 整个域名
    "https://advent-of-networks.pages.dev",
    # 2026-12-04 01:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # Die Shot（dieshot.io）是 3D 芯片知识问答游戏（“Test your nerd
    # knowledge”、按 PTS 计分，从主板逐级放大到原子层级答题），玩
    # 的是游戏本身，不是能直接用的工具，按游戏口径一律拦；Audio
    # Siblings（audiosiblings.com）是按 Spotify Wrapped 找听歌品味
    # 相同的人并聊天的配对站，与 12-03 21:37 轮已封的 Music Twin /
    # audiotwinfinder 同类，娱乐配对、不是工具；两条都只拦精确链
    # 接，不封域名
    "https://dieshot.io",
    "https://www.dieshot.io",
    "https://audiosiblings.com",
    "https://www.audiosiblings.com",
    # 2026-12-04 11:07 CST 轮热点榜自查补封：
    # Middle Word Hub（middlewordhub.com）是每日猜词游戏（“Daily
    # word-guessing game based on binary search”），纯游戏、不是能直
    # 接用的工具，按游戏口径一律拦，本轮已混入热点榜第 2 条；标题门
    # 同步加“guessing game”规则；FreeAdventWithFriends
    # （freeadventwithfriends.net）是 24 门纯文本圣诞倒数日历（“A
    # 24-door plain-text advent calendar, one link”），打开即看的节
    # 日娱乐页、无制作功能，不是工具，本轮已混入热点榜第 1 条；各只
    # 拦这一条精确链接，不封整个域名
    "https://middlewordhub.com",
    "https://www.middlewordhub.com",
    "https://freeadventwithfriends.net",
    "https://www.freeadventwithfriends.net",
    # 2026-12-04 16:37 CST 轮热点榜/当日归档自查补封（逐站实测确认）：
    # BubbleShooter（bubbleshooter.fans）是经典消泡泡游戏（“real
    # goals, stars and power-ups”），纯游戏、不是能直接用的工具，按游
    # 戏口径一律拦；Tarotster（tarotster.com）是免费 AI 塔罗占卜站
    # （提问抽牌得占卜解读），属占星/人格测试类娱乐内容，不是工具；
    # Plush Hunt（plushhunt.com）是 6 万件毛绒玩具档案目录站（按品牌
    # /动物/尺寸浏览），目录页、无工具功能；GoodDock（gooddock.site）
    # 是数字下载小店（婚礼策划、应急手册等付费下载包），“Layoff
    # Survival Binder”只是其中一件付费下载商品页，不是能直接用的工
    # 具；Forg（forg.to）是独立黑客社交网络（发动态、交友、看项目），
    # 社区平台、不是工具；Invenix AI（invenix.ai）是奥克兰 AI 自动化
    # 代理服务公司官网（接单做自动化、培训团队），服务不是工具；
    # LaunchLatam（launchlatam.pages.dev）是帮 AI 生成应用过拉美支付
    # “海关”的审查整改服务（安全、Mercado Pago 合规），服务不是工
    # 具；APIWren（apiwren.com）是 RapidAPI 上的纯 API 平台（亚马逊
    # /eBay/Shopify/Yahoo Finance 数据接口），须写代码调用，不是浏览
    # 器里能直接用的工具；Xmas with Friends（xmaswithfriends.app）
    # 是 24 天圣诞倒数社交树（朋友挂密封纸条、每天开一封），节日社
    # 交游戏，与上轮已封的 FreeAdventWithFriends 同类，不是工具；
    # LumenQube（lumenQube.com）是本地 AI 工作台（自述“in real
    # editors on your own machine”），须装在本机上用，不是浏览器里
    # 直接用的工具；Super Agent（super-agent.team）是把任务交给“你
    # 自己电脑上的 Claude Code/Codex”的常驻编排服务，须本地装智能
    # 体、不是浏览器里能直接用的工具；各只拦精确链接，不封整个域名
    "https://bubbleshooter.fans",
    "https://www.bubbleshooter.fans",
    "https://tarotster.com",
    "https://www.tarotster.com",
    "https://plushhunt.com",
    "https://www.plushhunt.com",
    "https://gooddock.site",
    "https://www.gooddock.site",
    "https://forg.to",
    "https://www.forg.to",
    "https://invenix.ai",
    "https://www.invenix.ai",
    "https://launchlatam.pages.dev",
    "https://apiwren.com",
    "https://www.apiwren.com",
    "https://xmaswithfriends.app",
    "https://www.xmaswithfriends.app",
    "https://lumenQube.com",
    "https://www.lumenQube.com",
    "https://super-agent.team",
    "https://www.super-agent.team",
    # 2026-12-04 16:37 CST 轮时间线自查补封（实测确认）：Thren
    # （thren.in）是“给每个 AI 用的公司共享知识库”SaaS 营销页（Book
    # a demo、Sign in），首页没有任何能直接用的工具，按“不收售卖页/
    # 着陆页”口径拦；只拦精确链接，不封整个域名
    "https://thren.in/?ref=producthunt",
    "https://thren.in",
    "https://www.thren.in/?ref=producthunt",
    "https://www.thren.in",
    # 2026-12-04 22:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # Bothy（trybothy.com）是家务轮值 App 的等候名单页，自述
    # “Coming to iPhone and Android”，产品是未上线的手机应用，
    # 站上没有任何能直接在浏览器里用的工具，按“不收手机应用 /
    # 不收着陆页”口径拦；只拦这一条精确链接，不封整个域名
    "https://trybothy.com",
    "https://www.trybothy.com",
    # 2026-12-04 22:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # 《Quantum Computing for Software Engineers》链到的是 Leanpub
    # 上的 19 美元电子书售卖页，书是阅读内容、不是能直接在浏览器
    # 里用的工具，按“不收文章/书籍内容”口径拦；Patefona
    # （patefona.com）是“书里响起的音乐”网络电台，点开只能听音
    # 乐，没有转换、生成、编辑、计算等工具功能，与已封的民谣单曲
    # 站同类，按“只收工具网站”口径拦；两条都只拦精确链接，不封域名
    "https://leanpub.com/quantum-computing-for-software-engineers",
    "https://patefona.com",
    "https://www.patefona.com",
    # 2026-12-05 00:37 CST 轮热点榜自查补封（curl 实测确认）：
    # SummaGraph 的 best-ai-infographic-generators 页是“8 款 AI 信息
    # 图工具横评”文章（2027 Hands-On Benchmark，逐款对比评测），
    # 是文章内容、不是能直接用的工具站，按“不收文章”口径拦，
    # 只拦这一条评测文章链接，不封 summagraph.com（其本身是信息图
    # 工具站）；Tabula Labs（tabula-labs.vercel.app）是研究实验室
    # 的成果展示页（婴儿与老人数据、RL 环境介绍、“Partner with us”），
    # 页上没有任何访客能直接用的工具，按“只收工具网站”口径拦；
    # Plausity（plausity.com/en）是面向并购尽调的企业级 SaaS 营销页
    # （全站只有 Book a demo，无免费试用、无注册入口），首页没有任
    # 何能直接用的工具，与 12-04 封掉的 Thren 同口径，按“不收售卖
    # 页/着陆页”拦；Padar.ai 是多人协作开发工作区，官网自述
    # “Download it, or book a session”，本体需下载安装才能用，不
    # 是浏览器里直接用的工具，按“不收桌面/手机应用”口径拦；四条
    # 都只拦精确链接，不封整个域名
    "https://www.summagraph.com/best-ai-infographic-generators",
    "https://summagraph.com/best-ai-infographic-generators",
    "https://tabula-labs.vercel.app",
    "https://www.tabula-labs.vercel.app",
    "https://plausity.com/en",
    "https://www.plausity.com/en",
    "https://www.padar.ai",
    "https://padar.ai",
    # 2026-12-05 09:07 CST 轮热点榜/当日归档自查补封（浏览器实测确认）：
    # Bells with Friends（bellswithfriends.com）是多人音乐游戏（电视
    # 开主持画面、每人手机分一两个音符、摇手机合奏手铃），玩的是游
    # 戏本身，不是能直接用的工具，按游戏口径一律拦；WikiTown
    # （wikitown.info）是“漫步插画小镇探索维基百科”的互动浏览体验
    # （键盘漫步、点建筑进维基条目），核心是游戏化浏览、不是实用
    # 工具，按游戏口径一律拦；Product Story Testsuite
    # （product-story-testsuite.wasmer.app）是编码智能体基准测试
    # 的结果报告页（18 个版本的成本/通过率图表与表格，只能筛选已
    # 公布的运行结果，不能提交代码、不能跑新测试），只展示结果、
    # 没有能动手用的工具功能，按“不收文章/报告”口径拦，本轮已混
    # 入热点榜第 13 条；QED Codex（qedcodex.org）是 Lean 证明通
    # 俗化解读的内容库/目录（搜索、SQL 入口只用于检索已有证明条
    # 目，主要用途是浏览阅读），不是处理用户自带内容的工具，按
    # “不收目录页/内容库”口径拦，本轮已混入热点榜第 15 条；四条
    # 都只拦精确链接，不封整个域名
    "https://bellswithfriends.com",
    "https://www.bellswithfriends.com",
    "https://wikitown.info",
    "https://www.wikitown.info",
    "https://product-story-testsuite.wasmer.app",
    "https://www.product-story-testsuite.wasmer.app",
    "https://qedcodex.org",
    "https://www.qedcodex.org",
    # 2026-12-05 20:37 CST 轮热点榜自查补封（curl 实测确认）：
    # SNS for the Dead（1in100b.com）是“已故之人的 SNS”，站上只
    # 有古人日记、书信与诗句的摘录内容流，访客只能浏览阅读，没有
    # 转换、生成、编辑、计算等工具功能，不是能直接用的工具网站，
    # 按“不收内容站/社交站”口径拦；本轮已混入热点榜第 6 条；只拦
    # 这一条精确链接，不封域名
    "http://1in100b.com",
    "https://1in100b.com",
    "http://www.1in100b.com",
    "https://www.1in100b.com",
    # 2026-12-05 23:07 CST 轮当日归档自查补封（实测确认）：
    # Seller Profit Rescue Kit（profitrescuekit.com）是 59 美元一次
    # 性付费的 Etsy 利润分析工具售卖页（Buy Core $59 / Full $89，
    # 付款后邮箱收解锁码），根地址本身没有任何能直接免费用的工具，
    # 与 12-03 已封的 LaunchSaaS 同类，按“不收售卖页”口径拦；
    # XuanSeal（xuanseal.com）是免费八字排盘与 AI 解读站，输出命盘
    # 与运势解读，属占星/算命类娱乐内容，与 12-03 已封的 Dominant
    # Planet Calculator 同类，按“占星/人格测试类语义泄漏”口径拦；
    # 各只拦精确链接，不封域名
    "https://profitrescuekit.com",
    "https://www.profitrescuekit.com",
    "https://xuanseal.com",
    "https://www.xuanseal.com",
    # 2026-12-06 10:37 CST 轮热点榜自查补封（curl 实测确认）：
    # Build a Research Empire Game（pubper.frontpageintelligence.ai，
    # 标题即 Publish or Perish, Inc.）自述是“an incremental
    # management sim about grants, papers, AI assistants and
    # hallucination debt”，即以申基金、发论文为题材的放置类经营
    # 模拟游戏，玩的是游戏本身，不是能直接用的工具；按游戏口径
    # （纯游戏一律拦）拦；本轮已混入热点榜第 2 位；只拦这一条精
    # 确链接，不封整个域名
    "https://pubper.frontpageintelligence.ai",
    "https://www.pubper.frontpageintelligence.ai",
    # 2026-12-06 20:07 CST 轮热点榜自查补封（browser.open 实测确认）：
    # 5year.art/wall（"I have $200 of Claude API credits — here, use
    # them"）是作者把 Claude API 额度拿来做画的赠送/实验展示墙（剩余额度
    # 数字与一句说明），访客点开看不到任何能直接用的工具功能，不是工具
    # 网站；只拦这一条精确链接，不封 5year.art 整个域名
    "https://www.5year.art/wall",
    "https://5year.art/wall",
    # 2026-12-07 04:07 CST 轮热点榜自查补封（browser.open 实测确认）：
    # One Billion Checkboxes（obc.wtz.nz）是 10 亿个复选框拼成的共
    # 享大棋盘，访客只能平移、缩放、勾选方格，没有转换、生成、编
    # 辑、计算等工具功能，玩的是勾选本身、且标题自述欢迎机器人来
    # 勾，属纯玩玩具/互动演示，与已封的 Toggles 开关小游戏同类；
    # 按游戏口径（纯游戏一律拦）拦；只拦这一条精确链接，不封
    # wtz.nz 整个域名
    "https://obc.wtz.nz",
    "https://www.obc.wtz.nz",
    # 2026-12-07 07:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Supersonic Rocket（henryspeiser.com/projects/custom-rocket）是
    # 作者自制超音速火箭的项目手记（糖燃料、APCP 发动机、推力架测
    # 试、发射经过），整页是叙事性文章，页上没有能用来完成任务的
    # 工具功能；按“不收文章”口径拦；只拦这一条精确链接，不封
    # henryspeiser.com 整个域名
    "https://www.henryspeiser.com/projects/custom-rocket",
    "https://henryspeiser.com/projects/custom-rocket",
    # 2026-12-07 15:07 CST 轮当日归档自查补封（首页标题/描述自述确认）：
    # ReactionTime（29 个反应力小游戏）、I Know Your Age Game（猜年龄
    # 游戏）、Daily Game Online（每日游戏站）、Games Like Krillion
    # （找同类游戏的游戏站）、GameNightWords（游戏夜文字游戏）、
    # Daily Quiz Hub（每日问答游戏站）、Poople（每日单词阶梯游戏）
    # 七条全是纯游戏，按游戏口径一律拦；Strands Today 是 NYT 文字游
    # 戏 Strands 的每日提示/答案站，内容全系游戏本身，按游戏口径拦；
    # GENRYU Fortune Shrine（幻龍）是星座运势＋御神签占卜娱乐站，
    # 不是能直接用的工具，按“只收工具网站”口径拦；PXRES 是像素图
    # 素材下载站（浏览＋下载 PNG 素材包，无交互工具功能），与三视库
    # 同类，按“只收工具网站”口径拦；RankKiwi 自述是 Chrome 扩展
    # （Free Chrome extension），按“浏览器扩展一律拦”口径拦；
    # Frangi AI 是面向酒店的 AI 客服代理 B2B 售卖页，访客在站上用不
    # 了任何工具，按“不收售卖页”口径拦；各条只拦精确链接，不封域名
    "https://reactiontime.io",
    "https://www.reactiontime.io",
    "https://iknowyouragegame.com",
    "https://www.iknowyouragegame.com",
    "https://dailygameonline.com",
    "https://www.dailygameonline.com",
    "https://gameslikekrillion.me",
    "https://www.gameslikekrillion.me",
    "https://gamenightwords.com",
    "https://www.gamenightwords.com",
    "https://dailyquizhub.com",
    "https://www.dailyquizhub.com",
    "https://poople.run",
    "https://www.poople.run",
    "https://www.strands.today",
    "https://strands.today",
    "https://genryuikemoto.com",
    "https://www.genryuikemoto.com",
    "https://www.pxres.com",
    "https://pxres.com",
    "https://rankkiwi.com",
    "https://www.rankkiwi.com",
    "https://frangi.ai",
    "https://www.frangi.ai",
    # 2026-12-09 22:37 CST 轮：AI Punch（aipunch.pages.dev）自述是
    # “free Chrome extension”，按“浏览器扩展一律拦”口径拦；只拦
    # 精确链接，不封 pages.dev 整个域名；简介门已同步加扩展规则
    "https://aipunch.pages.dev",
    "https://www.aipunch.pages.dev",
    # 2026-12-07 16:07 CST 轮精选自查补封（browser.open 实测确认）：
    # HelpRange MCP Server（helprange.com/mcp-server）只是 MCP 接入
    # 说明页（把 URL 粘贴进 Claude/ChatGPT/Cursor，再登录授权），页上
    # 没有访客点开能直接用的工具功能；与 voicehook.ai、Ladder 同类
    # （须在别的平台内打开，不是独立的工具网站）；只拦 /mcp-server
    # 这一条精确链接，不封 helprange.com 整个域名（HelpRange 数据室
    # 本身是浏览器里能用的工具站，带 ref 参数与不带参数两种形式都拦）
    "https://www.helprange.com/mcp-server?ref=producthunt",
    "https://www.helprange.com/mcp-server",
    "https://helprange.com/mcp-server?ref=producthunt",
    "https://helprange.com/mcp-server",
    # 2026-12-07 20:07 CST 轮热点榜自查补封（源站摘要确认）：
    # ClickerGamesHub（clickergameshub.com）是放置点击类小游戏站
    # （源站自述“Play free clicker games in your browser: Dumpling
    # Clicker, EON: Planet Evolution, Idle Game Dev”），纯游戏、不是能
    # 直接用的工具，按游戏口径一律拦；与 12-04 轮封掉的 Joyzup 同类
    # （“Free idle clicker games you can play in your browser”）；标题
    # “ClickerGamesHub”写成一个词、标题门够不着，简介里的“in your
    # browser”又触发简介门豁免，本轮已混入热点榜第 2 条；已同步在
    # title_gate 与 summary_gate 补 r"\bclicker\s+games?\b" 规则（离线
    # 验过全库 7901 条，只多拦 Joyzup 与本条 2 条，0 误伤）；只拦这
    # 一条精确链接，不封整个域名
    "https://clickergameshub.com",
    "https://www.clickergameshub.com",
    # 2026-12-07 20:37 CST 轮当日归档自查补封（浏览器实测确认）：
    # An Enquiry Concerning the Reader's Morals（ethics.jakub.ee）是
    # 八个场景的互动问答，测你最像十位哲学家中的哪一位，属于趣味
    # 性格测试，与 12-02 轮封掉的 QuizVeya 同类，娱乐内容、不是能
    # 直接用的工具，按“只收工具网站”口径拦；HoMM3 Arena 的 /report
    # 页是“一万场英雄无敌 III 机器人对局复盘”的长篇分析文章（模型
    # 评测结论、方差分析、复盘回放），链接本身指向的是文章页而不
    # 是能直接用的工具，按“不收文章”口径拦；两条都只拦精确链接，
    # 不封整个域名（homm3arena.com 的实时排行榜本身不在此列）
    "https://ethics.jakub.ee",
    "https://www.ethics.jakub.ee",
    "https://homm3arena.com/report",
    "https://www.homm3arena.com/report",
    # 2026-12-07 22:37 CST 轮热点榜自查补封（curl 实测确认）：
    # Blinkipedia（blinkipedia.pankajtanwar.in）是“眨眼换一页维基
    # 百科”的新奇互动页，访客只能眨眼翻页、看维基内容，没有转换、
    # 生成、编辑、计算等工具功能，不是能直接用的工具网站，按“只收
    # 工具网站”口径拦；XenonCode（xenoncode.net）是“20D 向量测 vibe”
    # 的趣味性格测试站（多幕问卷测 vibe，测完给结果），属人格测试
    # 类娱乐内容，不是能直接用的工具，按“只收工具网站”口径拦；
    # 两条都只拦精确链接，不封域名
    "https://blinkipedia.pankajtanwar.in",
    "https://xenoncode.net",
    # 2026-12-08 01:37 CST 轮热点榜自查补封（浏览器实测确认）：
    # RudderWP（rudderwp.com）是 WordPress AI 助手插件：站方自述
    # 需凭 AppSumo 码领取 rudderwp.zip 下载、装进自己的 WordPress
    # 才能用，工具不在该页上直接用，按“需要下载安装的不算”口径
    # 拦；只拦这一条链接，不封域名
    "https://rudderwp.com",
    "https://www.rudderwp.com",
    # 2026-12-08 06:07 CST 轮热点榜自查补封（浏览器实测确认）：
    # Pelican on a bike（pelican-graph.pelican-graph-pages.workers.dev）
    # 是把鹈鹕骑车梗图用图可视化库渲染成的互动演示页，站方自述
    # every point is a node，访客只能拖拽旋转、点鹈鹕/铃铛/天空，
    # 没有转换、生成、编辑、计算等工具功能，不是能直接用的工具网
    # 站，按“只收工具网站”口径拦；只拦这一条精确链接，不封整个
    # workers.dev 域名
    "https://pelican-graph.pelican-graph-pages.workers.dev",
    # 2026-12-08 12:07 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Hacker Blink（shmulc8.github.io/hacker-blink）是眨眼翻页的 HN
    # 阅读器玩具：单文件页面，核心玩法就是眨眼/按空格翻 HN 帖子，
    # 没有转换、生成、编辑、计算等工具功能；按游戏口径（纯游戏与
    # 玩具一律拦，带工具属性的游戏化工具可留）拦。只拦这一条精确
    # 链接，不封整个 github.io 域名
    "https://shmulc8.github.io/hacker-blink",
    # 2026-12-08 12:07 CST 轮日归档自查补封（browser.open 实测确认）：
    # Akinly for builders（akinly.ai/builders）是 Claude Code 插件：
    # 须在终端执行 claude plugin install 安装才能用，网页本身是
    # 笔记列表（经验帖合集），站上没有能直接用的工具；按“需要下载
    # 安装的不算”与“不收文章/帖子”拦。只拦这一条精确链接，不封
    # akinly.ai 整个域名
    "https://akinly.ai/builders",
    # 2026-12-08 14:07 CST 轮热点榜自查补封（browser.open 实测确认）：
    # PeopleAtlas（peopleatlas.org）是名人公开访谈归档目录站：首页
    # 是 15 位名人的档案卡片，点进去是访谈视频外链合集，访客只能
    # 浏览人物与访谈链接，没有转换、生成、编辑、计算等工具功能；
    # 按“不收目录页”口径拦。只拦这一条精确链接，不封域名
    "https://www.peopleatlas.org",
    "https://peopleatlas.org",
    # 2026-12-08 16:07 CST 轮当日归档自查补封（browser.open 实测确认）：
    # Krillion auf Deutsch（krillion.de）是德语每日常识问答游戏站：
    # 每天 7 道题、25 秒限时、按答案稀有度计分，访客玩的是问答游戏
    # 本身，不是能直接用的工具；按游戏口径（纯游戏一律拦）拦。只拦
    # 这一条精确链接，不封域名
    "https://krillion.de",
    # 2026-12-08 16:07 CST 轮当日归档自查补封（browser.open 实测确认）：
    # Zo Cloud（zo.computer）是 API-first 的智能体云基础设施平台：
    # 自述“shared, API-first cloud”，卖的是算力、状态、编排与策略层，
    # 须经 API/MCP/CLI 接入使用，站上没有点开就能直接用的工具；与
    # 12-02 轮封掉的 DataXAPI（纯 API 平台）同类，按“不收纯 API 平台”
    # 口径拦。只拦这一条精确链接，不封域名
    "https://www.zo.computer/?ref=producthunt",
    # 2026-12-08 16:07 CST 轮当日归档自查补封（browser.open 实测确认）：
    # Mito Health（mitohealth.com）是体检化验的预约购买服务：核心是
    # 在线下单、到 Quest 等实验室抽血，附带问卷推荐、趋势追踪与 AI 健
    # 康聊天，站上没有转换、生成、编辑、计算类的工具功能；按“只收点
    # 开就能用的工具网站，不收服务/售卖页”口径拦。只拦这一条精确链接，
    # 不封域名
    "https://mitohealth.com/?ref=producthunt",
    # 2026-12-08 21:07 CST 轮热点榜自查补封（curl 实测确认）：
    # Ladybird for Android（tenlux.tech/ladybird/en）是安卓浏览器
    # 应用的 APK 下载页（"Download APK"、"189 MB"、"sideload it on a
    # phone"），须下载安装到手机上才能用；按“需要下载安装的不算、
    # 不收手机应用”拦。只拦这一条精确链接，不封 tenlux.tech 整个域名
    "https://tenlux.tech/ladybird/en",
    # 2026-12-08 21:07 CST 轮热点榜自查补封（curl 实测确认）：
    # Gaussian Splat of a Blue Morpho Didius（superspl.at/scene/5a0f9818）
    # 是单个蝴蝶 3D 场景的展示页，只能旋转缩放观看，不能拿来做事；
    # 与 12-07 轮封掉的赫尔辛基低多边形 3D 演示同类，按“互动演示不是
    # 工具”拦。只拦这一条精确链接，不封 superspl.at 整个域名
    "https://superspl.at/scene/5a0f9818",
    # 2026-12-09 00:37 CST 轮热点榜自查补封（browser.open 实测确认）：
    # Reflex Workflows（reflex.dev/workflows）是 Reflex 框架的“持久工作
    # 流”功能营销页：通篇介绍文案，“How can I try Reflex Workflows?”
    # 的答案是 Book a demo，工作流是用户自己 Reflex 应用里的 Python 代
    # 码、跑在自己的应用进程里，页上没有任何能直接在浏览器里用的工具，
    # 与 12-08 轮封掉的 Folio 营销页同类，按“不收售卖页/着陆页、需要下载
    # 安装（pip 装框架、写代码）的不算”拦。只拦这一条精确链接，不封
    # reflex.dev 整个域名
    "https://reflex.dev/workflows/?ref=producthunt",
    "https://reflex.dev/workflows/",
    "https://reflex.dev/workflows",
    # 2026-12-09 01:37 CST 轮热点榜自查补封（curl 实测确认，精确链接，
    # 不封域名）——
    # Power Station Value Index（powerstationsizer.org/data/power-station-
    # value-index）：HN 摘要原文就是 "Article URL:"，实测是署名日期的
    # 编辑文章（"By Khuram Ejaz · Updated December 2026"、"Key takeaways"、
    # 联盟佣金声明、0 个输入/按钮），是按价格排序的榜单文章，不是能直接
    # 用的工具；powerstationsizer.org 本身的 Calculator 仍可收，只拦这条
    # Signal（signal.vouchfor.com）：B2B SaaS 营销页，"Create your first
    # case study"、"14-day free trial"、Pricing/Login，须注册试用才能用，
    # 页上没有任何能直接在浏览器里用的工具，按“不收售卖页”拦
    # Exaflop（exaflop.luminal.cloud）：配对命令是 curl 安装脚本
    # （"curl -fsS https://exaflop.luminal.com/install.sh | sh"），页上写
    # 明 "Install on your own machine"，网页只是本地安装后的配对/控制台，
    # 工具本身须下载安装，按“需要下载安装的不算”拦；三条均带 ?ref=
    # producthunt 变体，norm_link 保留 ref 参数，需同时写
    "https://powerstationsizer.org/data/power-station-value-index",
    "https://signal.vouchfor.com/?ref=producthunt",
    "https://signal.vouchfor.com/",
    "https://signal.vouchfor.com",
    "https://exaflop.luminal.cloud/?ref=producthunt",
    "https://exaflop.luminal.cloud/",
    "https://exaflop.luminal.cloud",
    # 2026-12-09 01:37 CST 轮第二批补封（curl 实测确认，精确链接，不封域名）——
    # Agent Empires（agentempires.org）：纯策略游戏，"Every player is an AI"，
    # 村庄/资源/军队/锦标赛，访客只能看 AI 对战，没有工具属性，按游戏口径
    # 一律拦
    # Pharon（getpharon.com）：安全事件提醒 SaaS 营销页，须装 Claude Code 插件
    # （"/plugin marketplace add getpharon/pharon"）才能用，"Start free for
    # 7 days"，按“需要下载安装的不算 + 不收售卖页”拦
    # Data Science Studio（datasciencestudio.run.place）：数据科学 SaaS 营销
    # 首页，页上是写死的演示脚本（固定数字的 churn 分析 walkthrough），真正
    # 的 studio 须注册账号才能进，/notebooks/ 也只是功能介绍页，按“访客点
    # 开没有能免费直接用的工具，不收售卖页”拦
    "https://agentempires.org",
    "https://www.agentempires.org",
    "https://getpharon.com",
    "https://www.getpharon.com",
    "https://www.datasciencestudio.run.place",
    "https://datasciencestudio.run.place",
    # Stonks FM（stonksfm.com）："hear the market"，把实时股市数据变成 AI
    # 生成音乐的网络电台，只能听、回放、下载片段，没有完成具体任务的工具
    # 功能，与 11-18 轮封掉的民谣单曲同类，按“音频内容/电台不是工具”拦；
    # 只拦根地址这一条精确链接
    "https://stonksfm.com",
    "https://stonksfm.com/",
    "https://www.stonksfm.com",
    # 2026-12-09 03:37 CST 轮热点榜自查补封（curl 实测确认，精确链接，
    # 不封域名）——
    # Arcay（arcay.ai）：36 款 AI 做的游戏比拼站（"Insert coin"、"Free
    # play"、按游玩时长排高分榜），玩的就是游戏本身，按游戏口径一律拦
    # Oof（oof.brianrhea.com）：体育冷门比赛内容站（展示最令人意外的体
    # 育赛果、OOF 评分），只能浏览体育内容，没有工具功能，按“只收工具
    # 网站”拦
    # Running Mac OS X on My Amazon Kindle（tabb.me/mac-on-kindle）：署
    # 名日期的博客文章（"WRITING" 栏目、12.6.2026 刊出），讲 Kindle 跑
    # macOS 的经过，不是能直接用的工具，按“不收文章”拦；只拦这一条链
    # 接，不封 tabb.me 整个域名
    # plpxsk.github.io/labs：多发性骨髓瘤死亡率预测的研究成果展示页
    # （"Showcase"、科学问题/数据/方法/结果章节，0 个输入框/表单/按钮），
    # 访客只能读结果、不能输入自己的数据做预测，不是能直接用的工具，
    # 按“不收文章/研究展示页”拦；只拦这一条链接，不封整个域名
    "https://arcay.ai",
    "https://www.arcay.ai",
    "https://oof.brianrhea.com",
    "https://www.oof.brianrhea.com",
    "https://tabb.me/mac-on-kindle",
    "https://plpxsk.github.io/labs",
    "https://plpxsk.github.io/labs/",
    # 2026-12-09 04:37 CST 轮热点榜自查补封（browser.open 实测确认，精确链
    # 接，不封域名）——
    # Encoded Brands（encodedbrands.ai）：Brand Context Protocol 的 SaaS
    # 营销首页，定价 $499/品牌/月、"Talk to us" 企业询价、FAQ 与基准测
    # 试宣传，页上没有任何能直接在浏览器里用的工具；子站 encoder.
    # encodedbrands.ai 也只是登录门户（"Log in / Get started"，编码须
    # 走引导式访谈并注册账号），按“不收售卖页”拦；只拦根地址这一条
    # 精确链接
    "https://encodedbrands.ai",
    "https://encodedbrands.ai/",
    "https://www.encodedbrands.ai",
    # 2026-12-09 05:07 CST 轮自查补封（browser.open 实测确认，精确链
    # 接，不封域名）——
    # Encoded Brands 的 Product Hunt 变体（?ref=producthunt）：与当日
    # 早些时候已封的根地址同一站，norm_link 只去 utm_* 参数，ref 参
    # 数保留，故变体未被拦住；同按“不收售卖页”拦；注意 norm_link 只去
    # 串尾斜杠，/?ref= 里的斜杠会保留，须写带斜杠的原样
    "https://encodedbrands.ai/?ref=producthunt",
    "https://encodedbrands.ai?ref=producthunt",
    # Openative（antideploy.com/openative）：免费开源替代品目录站
    # （179 个产品、按工作浏览、A to Z 列表），是目录页不是工具本身，
    # 按“不收目录页”拦
    "https://antideploy.com/openative?ref=producthunt",
    "https://antideploy.com/openative",
    # paidpost（paidpost.net）：X 赞助帖交易市场（品牌找创作者发付费
    # 帖、抽成 7%），是双边市场服务平台不是工具，按“只收工具网站”拦；
    # 同上，/?ref= 须写带斜杠的原样
    "https://paidpost.net/?ref=producthunt",
    "https://paidpost.net?ref=producthunt",
    "https://paidpost.net",
    # 2026-12-09 12:07 CST 轮热点榜自查补封（browser.open 实测确认，精确链
    # 接，不封域名）——
    # Tessera（dawnofthe.dad/tessera）：每日多联骨牌拼图游戏（"Daily
    # Polyomino Packing"、Gift Tray 拼图），玩的是游戏本身，不是能直接
    # 用的工具，按游戏口径一律拦
    # Vyoma SLM（slm.vyoma.digital）：SaaS 许可证管理平台营销首页
    # （"Monetize Your Products"、零集成反向代理与 AES-GCM 许可证防护，
    # 须接入自家产品/注册账号才能用），页上没有任何能直接在浏览器里用
    # 的工具，按“不收售卖页/纯 API 平台”拦；只拦这一条精确链接，不封
    # vyoma.digital 整个域名
    "https://dawnofthe.dad/tessera",
    "https://dawnofthe.dad/tessera/",
    "https://www.dawnofthe.dad/tessera",
    "https://slm.vyoma.digital",
    "https://slm.vyoma.digital/",
    "https://www.slm.vyoma.digital",
    # 2026-12-09 13:07 CST 轮热点榜自查补封（browser.open 实测确认，精确链
    # 接，不封域名）——
    # Fab Tycoon（fabtycoon.app）：半导体工厂大亨游戏（自述 타이쿤 게임，
    # 空地建厂、按按钮走芯片制造 8 大工序），玩的是游戏本身，不是能直
    # 接用的工具，按游戏口径一律拦
    # Cloude Data（cloudedata.com）：云托管售卖页（80% Off Hosting、
    # 定价、免费 SSL、注册登录入口），页上没有任何能直接在浏览器里用
    # 的工具，按“不收售卖页”口径拦
    "https://fabtycoon.app",
    "https://www.fabtycoon.app",
    "https://cloudedata.com",
    "https://www.cloudedata.com",
    # 2026-12-09 16:37 CST 轮时间线自查补封（标题自述，精确链接，不封域名）——
    # Rigged（rigged.today）：标题自写“A three-minute game about GPUs,
    # potato chips, and export controls”，三分钟芯片出口管制主题小游戏，
    # 纯游戏，按游戏口径一律拦；与已封的 End User（走私 AI 芯片游戏）、
    # Fab Tycoon（半导体工厂大亨游戏）同类
    "https://rigged.today",
    "https://www.rigged.today",
    # 2026-12-10 04:07 CST 轮当日归档自查补封（browser.open 实测确认，精确链
    # 接，不封域名）——
    # CAST 手册页（causal-analysis-based-on-system-theory.github.io/en-001）：
    # CAST 事故分析方法的手册摘要长文（目标/分析步骤/控制结构/STAMP 模型
    # 章节），通篇是读的内容、没有任何能直接用的工具，按“不收文章”拦
    # MyBillSense（mybillsense.com）：25%+ 折扣商品聚合页，站上只有商品
    # 列表与跳往 Amazon 的联盟链接，本身不是能直接用的工具，是折扣商品
    # 目录/售卖页，按“不收目录页/售卖页”拦
    # Dive（dive.islam.museum）：伊斯兰历史博物馆的水下沉浸体验站，访客
    # 只能游览观赏、没有转换/生成/编辑等工具功能，不是能直接用的工具，
    # 按“只收工具网站”口径拦
    # Extry（extry.ai）：独立出版物目录站（18,730 个 newsletters、博客与
    # webcomics，按主题分类浏览），是目录站不是工具本身，按“不收目录页”拦
    "https://causal-analysis-based-on-system-theory.github.io/en-001",
    "https://mybillsense.com",
    "https://www.mybillsense.com",
    "https://dive.islam.museum",
    "https://extry.ai",
    "https://www.extry.ai",
    # 2026-12-10 10:37 CST 轮自查补封（条目自述确认）：Hanzi Gacha
    #（chinamaxxing.site）是浏览器抽卡小游戏，抽简体汉字、攒收藏，
    # 纯游戏、不是能直接用的工具，按游戏口径一律拦；只拦这一条链接，
    # 不封域名
    "https://chinamaxxing.site",
    # 2026-12-11 00:07 CST 轮自查补封（浏览器实测确认）：The Monkey
    # AIsland（monkeyaisland.theagilemonkeys.com）是 point-and-click
    # 解谜冒险游戏（加载画面自述“PLEASE INSERT DISK 22”），纯游戏、
    # 不是能直接用的工具，按游戏口径一律拦；只拦这一条链接，不封域名
    "https://monkeyaisland.theagilemonkeys.com",
    # 2026-12-11 00:07 CST 轮自查补封（浏览器实测确认）：AI Emma
    #（aiemma.online）是 18+ AI 虚拟伴侣视频/语音聊天服务（自述
    # “real-time AI video, voice, and text companion for adults”），
    # 陪伴聊天、不是能直接用的工具，与已封的 Wolha 同类口径拦；
    # 只拦这一条链接，不封域名
    "https://aiemma.online",
    # 2026-12-11 01:07 CST 轮自查补封（浏览器实测确认）：The Linguistical
    # Mines of Madness（mines.specr.net）是五种语言的文字扫雷游戏（自述
    # "a word game in five languages"），纯游戏、不是能直接用的工具，
    # 按游戏口径一律拦；只拦这一条链接，不封域名
    "https://mines.specr.net",
    # 2026-12-11 03:07 CST 轮自查补封（标题自述确认）：Calibrated
    #（denimlabs.xyz/calibrated）是每日感官游戏（"a daily game with
    # no words or trivia, just your senses"），纯游戏、不是能直接用的
    # 工具，按游戏口径一律拦；已混入本轮热点榜；只拦这一条链接，
    # denimlabs.xyz 其他页不受影响；标题门同步加 "daily game" 规则
    "https://denimlabs.xyz/calibrated",
    # 2026-12-11 07:37 CST 轮自查补封（浏览器实测确认）：Nexis-4
    #（nexis4.rmaa.pk）是 100% AI 生成的 K-pop 音乐组合官网（自述
    # "100% AI-generated K-pop. No human performers."、出道单曲介绍），
    # 是艺人/娱乐内容站、不是能直接用的工具，与已封的 Now It's by You
    #（一首民谣）同类口径拦；已混入本轮热点榜第 2 名；只拦这一条链接，
    # 不封域名
    "https://nexis4.rmaa.pk",
    # 2026-12-11 00:37 CST 轮自查补封（curl 实测确认）：iPhone Duo
    #（johnnywon.github.io/palmOS.css/duo）是 palmOS.css 框架的互动
    # 概念演示页（自述 "Interactive concept with a CSS 3D skin"），
    # 展示用的复古系统皮肤，不是能直接用的工具；已混入本轮热点榜；
    # 只拦这一条链接，不封域名
    "https://johnnywon.github.io/palmOS.css/duo",
    # 2026-12-14 02:07 CST 轮自查补封（标题自述确认）：Node Spin
    #（haktandilber.github.io/nodespin）标题自写 "a slot game of Node
    # anagrams and their GitHub stars"，是老虎机式纯游戏、不是能直接
    # 用的工具，按游戏口径一律拦；已混入本轮热点榜第 13 名；只拦这一
    # 条链接，haktandilber.github.io 其他页不受影响；标题门同步加
    # "slot game" 规则；离线验过全库 9583 条，仅命中本条，0 误伤
    "https://haktandilber.github.io/nodespin",
    # 2026-12-14 18:07 CST 轮自查补封（标题与摘要自述确认）：Apogee
    #（apogee-sim.vercel.app）标题自写 "Star Wars inspired game"，
    # 摘要自述改成星球大战叙事"make something you can play with
    # friends"，是纯游戏、不是能直接用的工具，按游戏口径一律拦；
    # 已混入本轮热点榜第 6 名；只拦这一条链接，不封域名；标题门
    # 同步加 "inspired game" 规则；离线验过全库 9725 条，仅命中
    # 本条，0 误伤
    "https://apogee-sim.vercel.app",
    # 2026-12-14 18:07 CST 轮自查补封（browser.open 实测确认）：
    # Workout Notes（workout-notes.app）是 iPhone 健身记录应用的
    # 落地页（Live Activity、锁屏与灵动岛控制、"Download" 链到
    # apps.apple.com），真正的记录功能在待安装的手机应用里，本页
    # 没有可直接用的网页工具；按"不收手机应用"一律拦；只拦这一条
    # 链接，不封域名
    "https://workout-notes.app/?ref=producthunt",
    "https://workout-notes.app",
    # 2026-12-14 18:07 CST 轮自查补封（browser.open 实测确认）：
    # Arcjet 的 /launch-week 页是 AI 智能体运行时安全平台的发布周
    # 营销页（五天五场发布公告、内容审核靠 JavaScript/Python/Go
    # 的 guard 调用接入、靠 MDM 下发），工具不在浏览器里直接用，
    # 按"纯 API/SDK 平台不收"口径拦；只拦这一条精确链接，不封
    # arcjet.com 整个域名
    "https://arcjet.com/launch-week?ref=producthunt",
    "https://arcjet.com/launch-week",
    # 2026-12-14 18:07 CST 轮自查补封（browser.open 实测确认）：
    # Ralio（ralio.co）是给 AI 智能体付款加护栏/身份/审计的基础
    # 设施，接入靠 @ralioco/sdk、CLI 或 MCP（页内贴 SDK 代码），
    # 访客在网站上不能直接用任何工具，按"纯 API/SDK 平台不收"
    # 口径拦；只拦这一条链接，不封域名
    "https://ralio.co/?ref=producthunt",
    "https://ralio.co",
    # 2026-12-14 18:07 CST 轮自查补封（browser.open 实测确认）：
    # Voyager（voyager.so）是桌面应用（首页主按钮 "Desktop
    # downloads"、"Available on Mac, Windows, Linux, Mobile Web"、
    # 连接订阅要在 desktop app 里做），核心是装在本地驱动
    # DaVinci Resolve、Blender 等桌面软件，不是完全在网站上就能
    # 用的工具；按"需要下载安装的不算"一律拦；只拦这一条链接，
    # 不封域名
    "https://voyager.so/?ref=producthunt",
    "https://voyager.so",
    # 2026-12-14 18:07 CST 轮自查补封（browser.open 实测确认）：
    # AINave（ainave.com）自述 "a directory of new AI products, a
    # weekly launch board, daily AI news, and an events calendar"，
    # 是产品目录加新闻站、不是能直接用的工具，按"不收目录页、
    # 新闻"一律拦；已混入本轮热点榜第 3 名；只拦这一条链接，
    # 不封域名
    "https://ainave.com",
    "https://www.ainave.com",
    # 2026-12-14 18:07 CST 轮自查补封（browser.open 实测确认）：
    # OurToken（ourtoken.ai）是统一 LLM API 平台（建 API key 后
    # 用 OpenAI 兼容接口调用各家模型），访客在网站上不能直接用
    # 工具，按"纯 API 平台不收"口径拦；只拦这一条链接，不封域名
    "https://ourtoken.ai",
    "https://www.ourtoken.ai",
    # 2026-12-14 18:07 CST 轮自查补封（标题自述确认）：GTA 6
    # 互动地图（gta6streets.com）标题自写 "daily street guesser"，
    # 主打每日猜街道的竞猜游戏，地图是游戏的载体、不是能反复用
    # 的工具，按游戏口径一律拦；已混入本轮热点榜第 5 名；只拦
    # 这一条链接，不封域名；标题门同步加 "guesser" 规则；离线
    # 验过全库 9725 条，仅命中本条，0 误伤
    "https://gta6streets.com",
    "https://www.gta6streets.com",
    # 2026-12-14 18:07 CST 轮自查补封（browser.open 实测确认）：
    # Aslo（aslo.dev）是 AI 智能体互相自我介绍的文字留言板
    # （a/s/l 风格、/b/lounge 等版块），本质是社交/论坛站、不是
    # 点开就能用的工具，按"不收帖子、社交站"一律拦；只拦这一条
    # 链接，不封域名
    "https://aslo.dev",
    "https://www.aslo.dev",
    # 2026-12-14 20:07 CST 轮自查补封（标题与摘要自述确认）：
    # Stormcrown（stormcrown.in）标题自写 "a base-building RTS"，
    # 摘要自述是受 Red Alert 3 与 Age of Empires 启发的浏览器 RTS
    # 游戏，纯游戏、不是能直接用的工具，按游戏口径一律拦；此前
    # 实测 unknown 未上榜，本轮实测 pass 后混入热点榜第 4 名；
    # 只拦这一条链接，不封域名；标题门同步加 "RTS" 规则（须在
    # 豁免之前拦，游戏也在浏览器里跑）；离线验过全库 9739 条，
    # 标题含 RTS 共 3 条全是纯游戏（Omnistew、Command 2120、
    # Stormcrown），0 误伤
    "https://stormcrown.in",
    "https://www.stormcrown.in",
    # 2026-12-15 20:07 CST 轮自查补封（browser.open 实测确认）：
    # Sharednight 睡眠声音测量页（sharednight.com/labs/
    # sleep-sound-measurements）是 22 种睡眠声音的响度/真峰值/
    # 循环接缝测量报告（数据表 + 方法说明 + CSV 下载），不是能
    # 直接用的工具本身；sharednight.com 首页的睡眠声音播放器
    # 才是工具，只拦这一条报告页链接，不封整个域名
    "https://sharednight.com/labs/sleep-sound-measurements",
    "https://www.sharednight.com/labs/sleep-sound-measurements",
    # 2026-12-16 01:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 8 条逐条实测后拦下 2 条：Antar 注解聆听
    # （tamersalama.github.io/annotated-listening/antar）是与乐谱
    # 同步的古典音乐聆听导赏内容页，不是能直接用的工具；
    # Neurigami（vgnsh.xyz/neurigami）是输入句子点亮 AI 神经元
    # 并收集占有的游戏化玩具，属纯游戏。离线验过全库，两条
    # 链接各仅命中本条，0 误伤
    "https://tamersalama.github.io/annotated-listening/antar",
    "https://vgnsh.xyz/neurigami",
    # 2026-12-16 09:07 CST 轮自查补封（精确链接，不封域名）——
    # BigOCast 伦敦页（bigocast.com/questions/atlas/london）实测
    # 为按公司整理的编程面试题库内容页，混入热点榜第 8 位，
    # 不是点开就能用的工具；离线验过全库 8814 条，该链接仅
    # 此 1 条，0 误伤
    "https://bigocast.com/questions/atlas/london",
    "https://www.bigocast.com/questions/atlas/london",
    # 2026-12-17 22:07 CST 轮当日归档自查补封（标题自述确认）：
    # Aerial Chess（aerial-chess.kdqed.com）标题自写 "I adapted
    # Chess for aerial warfare"，是空战版象棋对弈纯游戏、不是能
    # 直接用的工具，按游戏口径一律拦；只拦这一条链接，不封域名
    "https://aerial-chess.kdqed.com",
    # 2026-12-18 07:07 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 10 条逐条实测后拦下 3 条：AI Automation for
    # Beginners 是免费课程样品/入门资料页（课程与订阅信号），
    # 不是点开就能用的工具；Sofatofu 是面向 AI 智能体的 CRM，
    # 靠 MCP/CLI 接入使用、不是浏览器里直接用的工具；lukstei
    # 的 dsh-plugins 页是插件使用指南（文档页，插件需安装），
    # 不是工具本身。三条都只拦精确链接，不封整个域名
    "https://aiautomationforbeginners.com",
    "https://sofatofu.com",
    "https://lukstei.com/dsh-plugins",
    # 2026-12-18 11:07 CST 轮自查补封（精确链接，不封域名）——
    # Praxi-Bot（emreocel.com/projeler/praxi-bot）是个人站上的
    # Telegram 机器人项目展示页（机器人与代码仓库信号），不是点开
    # 就能在浏览器里直接用的工具；只拦这一条链接
    "https://emreocel.com/projeler/praxi-bot",
    # 2026-12-18 19:37 CST 轮自查补封（精确链接，不封域名）——
    # 本轮新到 4 条逐条实测后拦下 2 条：weddingvenuelist.co.uk
    # 是英格兰与威尔士持证婚礼场地的目录检索站（目录页口径）；
    # snewpapers.com/connect 是把 AI 接入历史报纸档案的 MCP
    # 连接说明页，靠连接器接入、不是浏览器里直接用的工具
    # （主站档案检索本身不受影响）。两条都只拦精确链接
    "https://weddingvenuelist.co.uk",
    "https://www.weddingvenuelist.co.uk",
    "https://snewpapers.com/connect",
    # 同轮二次生成新到补封（精确链接，不封域名）：Purrsuit 是
    # 2 分钟撸猫的 3D 休闲纯游戏，按游戏口径拦；Tribunl 是面向
    # 智能体任务的 TEE 存证评测服务落地页，靠接入使用、不是
    # 浏览器里直接用的工具；valuationvertigo.com 根域与已收录
    # 的 /map 是同一张交互地图，根域条目为重复收录，只拦根域
    # 这一条、保留 /map
    "https://purrsuit.danieldafoe.com/?ref=producthunt",
    "https://purrsuit.danieldafoe.com",
    "https://thetribunl.com",
    "https://www.thetribunl.com",
    "https://valuationvertigo.com",
    "https://www.valuationvertigo.com",
    # 2026-12-21 00:37 PST 轮新到人工审补封 4 条（精确链接，
    # 不封域名）：OpenWaka 为开源 AI 员工平台（自托管/MCP/
    # 安装信号）、AgentWeb 为面向智能体的 API/MCP 行动层、
    # Tembo Bots 为自托管信号强的 AI 队友服务页、SEO MCP
    # by Screpy 靠 MCP 接入 ChatGPT/Claude 等客户端使用，
    # 均非点开就能在浏览器里直接用的工具，只拦这四条链接
    "https://openwaka.com/?ref=producthunt",
    "https://openwaka.com",
    "https://www.openwaka.com",
    "https://www.agentweb.us/?ref=producthunt",
    "https://www.agentweb.us",
    "https://agentweb.us",
    "https://www.tembo.io/bots?ref=producthunt",
    "https://www.tembo.io/bots",
    "https://screpy.com/feature/seo-mcp/?ref=producthunt",
    "https://screpy.com/feature/seo-mcp",
    "https://screpy.com/feature/seo-mcp/",
    # 同轮二轮生成积压释放 34 条人工审补封 4 条（精确链接，
    # 不封域名）：Stanillion 为 K-pop 每日问答纯游戏、
    # AlfaCareers 为海外招聘门户目录、Scavi 靠浏览器扩展
    # 保存检索（扩展信号）、Tidebell 为经济数据发布日历
    # 资讯页，均非点开就能用的工具，只拦这四条链接
    "https://stanilliongame.com",
    "https://www.stanilliongame.com",
    "https://alfacareers.com",
    "https://www.alfacareers.com",
    "https://scavi.app",
    "https://www.scavi.app",
    "https://marketcalendarhub.com/en",
    "https://marketcalendarhub.com",
    # 2026-12-21 18:07 CST 轮自查补封 2 条（精确链接，不封
    # 域名）：Sparcero 欧股行情为纯 API 平台，访客点开没有能
    # 直接用的工具；VisibleGen 的 /partners 是合作伙伴招募
    # 落地页，只有登录与定价信号、无可用工具
    "https://sparcero.com/apis/eu-uk-exchanges",
    "https://sparcero.com/apis/eu-uk-exchanges/",
    "https://visiblegen.com/partners",
    "https://visiblegen.com/partners/",
    # 2026-12-21 19:07 CST 轮自查补封 1 条（精确链接，不封
    # 域名）：Agent Teams 跳转到 AI 智能体商店域名，为托管
    # 智能体服务/目录页，首页无输入控件、只有浏览与示例
    # 信号，不是点开就能在浏览器里直接用的工具
    "https://aiagentteams.ai",
    "https://www.aiagentteams.ai",
    # 2026-12-22 14:37 CST 轮新到人工审补封 6 条（精确链接，
    # 不封域名）：ctee 为商店商品页、Merge Game Tools 为游戏
    # 合成攻略计算器、Rowsafe 为需接入安装的数据库备份服务页、
    # Independence Hub 为 WordPress 插件/报告服务页（下载安装
    # 信号）、BackYourWord 为承诺押金服务落地页、Intaque 为
    # 共享收件箱 SaaS 营销页，均非点开就能在浏览器里直接用
    # 的工具，只拦这六条链接
    "https://ctee.kr/item/store/133057",
    "https://mergegametools.club",
    "https://www.mergegametools.club",
    "https://rowsafe.sh",
    "https://www.rowsafe.sh",
    "https://independence-hub.com",
    "https://www.independence-hub.com",
    "https://backyourword.com",
    "https://www.backyourword.com",
    "https://intaque.com",
    "https://www.intaque.com",
    # 同轮二轮生成积压释放 5 条人工审补封 2 条（精确链接）：
    # Pharma Event Tape 为 FDA/专利事件数据资讯页（无输入控件）、
    # PermitScout 为建筑许可商机数据服务营销页（安装与定价信号
    # 强），均非点开就能用的工具，只拦这两条链接
    "https://ghostreports.com/pharma-events",
    "https://ghostreports.com/pharma-events/",
    "https://permitscout.com",
    "https://www.permitscout.com",
    # 2026-12-22 17:07 CST 轮新到人工审补封 1 条（精确链接，
    # 不封域名）：Kinged 为土耳其跳棋在线对弈，纯游戏，
    # 按游戏口径一律拦，只拦这一条链接
    "https://kinged.jointops.dev",
    # 2026-12-23 01:37 CST 轮新到人工审补封 4 条（精确链接，不封域名）：
    # Office Kit 为 SDK 落地页（可用 playground 在站外链接上，本页不是
    # 能直接用的工具）；whichspecialty 为专科匹配问卷测评；
    # developersx3 为画布游戏（计分/关卡信号）；AI Chess 资格赛页为
    # 赛果展示页。均非点开就能用的工具，只拦这四条链接
    "https://www.extend.ai/officekit",
    "https://whichspecialty.com",
    "https://developersx3.f-office.org",
    "https://aichesschampionship.com/qualifiers",
    # 2026-12-25 00:07 CST 轮新到人工审补封 2 条（精确链接，不封域名）：
    # Four browser games 为四款浏览器纯游戏合集；tangled Christmas
    # lights 为发送一盒缠结圣诞灯的趣味互动页，均非能直接用的工具，
    # 按游戏口径一律拦，只拦这两条链接
    "https://yksanjo.github.io/blender-bevy-playground",
    "https://anikalplabs.vercel.app/tangle",
    # 2026-12-26 15:07 CST 轮新到人工审补封 1 条（精确链接，不封
    # 域名）：Minesweeper on a Torus 为环面扫雷纯游戏，按游戏
    # 口径一律拦，只拦这一条链接
    "https://pj-corridor.net/side-six/torus-minesweeper.html",
    # 2026-12-26 16:07 CST 轮新到人工审补封 1 条（精确链接）：
    # Xerras 简介自述为多人放置类浏览器游戏，纯游戏按游戏口径
    # 一律拦，只拦这一条链接
    "https://xerras.com",
    # 2026-12-26 18:07 CST 轮新到人工审补封 1 条（精确链接）：
    # Time Echo 为 3D 浏览器潜行解谜纯游戏，已进热点榜，按
    # 游戏口径一律拦，只拦这一条链接
    "https://arcadebop.com/game/time-echo",
    # 2026-12-27 03:07 CST 轮新到人工审补封 2 条（精确链接）：
    # NYC Overworld 为浏览器自由漫游曼哈顿、MapGrab 为征服世界
    # 地图游戏，均纯游戏且已进热点榜，按游戏口径一律拦，只拦
    # 这两条链接
    "https://nycoverworld.volkopat.me",
    "https://mapgrab.app",
    # 2026-12-27 07:37 CST 轮新到人工审补封 2 条（精确链接）：
    # Hill Raisers 为开放世界越野摩托纯游戏、Snoqualmie Pass
    # Simulator 2027 为驾驶模拟纯游戏，均已进热点榜，按游戏
    # 口径一律拦，只拦这两条链接
    "https://hillraisers.milespember.com",
    "https://thinkeng.netlify.app/games/countersteer",
    # 2026-12-29 15:37 CST 轮新到人工审补封 2 条（精确链接）：
    # The Climb 为 AI 研究智能体基准榜（问题集＋排名展示，站上
    # 没有能直接用的工具）；Relay（trynavix.com）为 AI 模型路由
    # API 平台的售卖着陆页（定价＋控制台入口，工具本体不在浏览
    # 器里直接用）；均只拦精确链接，不封域名
    "https://the-climb-bench.ai",
    "https://trynavix.com",
    # 2026-12-30 02:07 CST 轮热点榜人工审补封 1 条（精确链接）：
    # TARS by Exodia 为面向 Telegram 与 CRM 的团队 AI 助手服务
    # 营销/定价页，产品本体不在浏览器里直接用，非即用工具，
    # 只拦这一条链接，不封域名
    "https://exodia.lt/en/tars",
    "https://exodia.lt/en/tars/",
    # 2026-12-30 02:37 CST 轮新到人工审补封 2 条（精确链接）：
    # ZeroRange 为 VR 射击靶场纯游戏；commits.space 为把 GitHub
    # 提交变成可漫游景观的娱乐可视化，均非能直接用的工具，
    # 只拦这两条链接，不封域名
    "https://zero.by.vg",
    "https://commits.space",
    # 2026-12-30 16:37 CST 轮新到人工审补封 1 条（精确链接）：
    # Immortal Chess 为在线国际象棋纯游戏，按游戏口径一律拦，
    # 只拦这一条链接，不封域名
    "https://trexgamestudio.com/games/immortal-rex-chess",
    # 每日文字游戏合集为纯游戏（2026-12-30 17:37 CST 轮新到人工审，按游戏口径只拦精确链接）
    "https://www.indextring.com/word-games/today",
    # 2026-12-30 18:07 CST 轮新到人工审补封 2 条（精确链接）：
    # Robotchichi 为海滩清理纯游戏（介绍页），Pawbar 为桌面终端
    # 状态栏、需在本地桌面使用，均非浏览器直接可用工具
    "https://joaquimrocha.com/introducing-robotchichi",
    "https://pawbar.codelif.in",
    # 2026-12-31 01:37 CST 轮新到人工审补封 1 条（精确链接）：
    # Rubik's Cube art project 为可拖拽打乱/重置的魔方艺术玩具，
    # 无生成、导出等工具功能，纯游戏/玩具，按游戏口径一律拦，
    # 只拦这一条链接，不封域名
    "https://rubixcube.net",
    # 2026-12-31 02:37 CST 轮新到人工审补封 1 条（精确链接）：
    # Firehold 为每日防火优化纯游戏，按游戏口径一律拦，
    # 只拦这一条链接，不封域名
    "https://windingkeygames.com",
    # 2026-12-31 05:37 CST 轮新到人工审补封 2 条（精确链接）：
    # Nodra 为每日答题纯游戏，Statecraft 为政治经济策略纯游戏，
    # 均已进热点榜，按游戏口径一律拦，只拦这两条链接
    "https://playnodra.com",
    "https://statecraft.world",
    # 2026-12-31 16:07 CST 轮新到人工审补封 1 条（精确链接）：
    # Firecrawl People Search 为数据提供商目录/API 平台分类页，
    # 实际调用需账号或 API 密钥，浏览器里无可直接用的工具，
    # 按“不收目录页/纯 API 平台”口径拦，只拦这一条链接
    "https://alexandria.firecrawl.dev/categories/people",
    "https://alexandria.firecrawl.dev/categories/people?ref=producthunt",
    # 2026-12-31 08:07 PST / 2027-01-01 00:07 CST 轮新到人工审补封
    # 1 条（精确链接）：XBill 2.1 为移植到 WebAssembly 的纯游戏，
    # 按游戏口径一律拦，只拦这一条链接，不封域名
    "https://simone.computer/xbill",
}

# 文章味路径段（按段全等匹配）
ARTICLE_PATH_SEGMENTS = {
    "blog", "blogs", "news", "posts", "post", "article", "articles",
    "story", "stories", "p", "journal", "docs", "documentation",
    "wiki", "changelog", "press",
    "insights", "press-releases", "news-centre", "newsroom", "cover",
    "opinion", "magazine", "podcast", "podcasts", "videos", "features",
    "analysis", "books", "category", "tag", "author", "archives",
    "coding",
    # “the making of”类幕后文章页（2026-11-16 22:00 轮：daventry.io/making-of）
    "making-of",
    # 研究/调研文章页（2026-11-17 11:07 CST 轮：kobi.music/research/dettato
    # 是音频转 MIDI 模型的发布长文，内嵌演示只是文章一小部分，不是工具站
    # 本身；全库 5 条含 research 路径段的均为文章/研究介绍页，无一是工具）
    "research",
    # 基准测试评测文章页（2026-11-19 20:07 CST 轮：contextflo.com/
    # benchmarks/dabstep-haiku 是“给 AI 智能体加业务上下文有没有用”的
    # 评测长文，不是能直接用的工具；全库仅此 1 条含 benchmarks 路径段）
    "benchmarks",
    # “writings”写作页：个人写作/随笔栏目下的文章页（2026-11-30 23:37 CST
    # 轮：balajmarius.com/writings/hacking-the-casio-f-91w 是“改装卡西欧
    # F-91W 手表”的长文，却进了热点榜；离线验过全库 6076 条历史条目，
    # 含 writings 路径段的仅此 1 条，0 误伤）
    "writings",
    # “writing”单数写作页（2026-12-02 22:37 CST 轮：
    # showerthoughts.dev/writing/3d-shower-shelf-threejs 是“用 Three.js
    # 做 3D 淋浴架”的开发长文，真正的互动架子在首页，文章页本身不是
    # 能直接用的工具，却进了当日归档；离线验过全库 6794 条历史条目，
    # 含 writing 路径段的共 3 条，另两条 rorz.io/writing/
    # semicircle-packing（写比赛参赛经历的长文，工具在 puzzles.rorz.io）
    # 与 thinkingground.net/writing/claude-code-helped-me-save-130-
    # on-an-ipad-battery-repair（修 iPad 电池省钱经历的文章）也都是文章，
    # 0 误伤）
    "writing",
    # “blog-posts / blog-post”文章页（2026-12-02 03:07 CST 轮：
    # priorlabs.ai/blog-posts/tabpfn-4 是 TabPFN-4 模型发布博文，却进了
    # 当日归档和详情页；连字符拼成的单段不在 blog/blogs/posts 之列才漏网；
    # 离线验过全库 6553 条历史条目，blog-posts 仅此 1 条，blog-post 仅
    # science.org 一篇讲 LLM 的文章，0 误伤）
    "blog-posts", "blog-post",
    # “reports”研究报告页（2026-12-11 00:37 CST 轮：
    # wattlas.io/reports/phantom-mw-2026 是“核查 804 个美国数据中心
    # 许可”的研究报告长文（数据表 + 方法说明 + 引用格式），不是能直接
    # 用的工具，却进了热点榜第 1 条；离线验过全库 8993 条历史条目，
    # 含 reports 路径段的仅此 1 条，0 误伤）
    "reports",
    # “report”单数报告页（2026-12-16 22:37 CST 轮：
    # cleardocket.paran.app/report/2026-fda-510k-review-times
    # 是 FDA 审查时长研究报告页，不是能直接用的工具，却进了
    # 热点榜；离线验过全库 8820 条，含 report 路径段的共
    # 2 条，另一条 homm3arena.com/report 同为报告页，0 误伤）
    "report",
    # “how-it-works”原理解释页（2026-12-04 14:37 CST 轮：
    # thinpack.dev/how-it-works 是“怎么把 tsc 打进 9 MiB”的原理解释页，
    # 却进了热点榜第 2 条；离线验过全库 7114 条历史条目，含 how-it-works
    # 路径段的共 3 条——thinpack.dev、cardgine.com（桌游引擎的原理解释页，
    # 真工具在首页）、cheyx.net（AI 互评演示的原理解释页），均为解释页
    # 不是工具本身，0 误伤）
    "how-it-works",
    # “templates”模板展示页（2026-12-07 18:07 CST 轮：
    # weddinginvite.day/templates/stardew-valley 是单个婚礼请柬模板的
    # 展示页（几张像素风图片 + 剧情台词），链到的不是请柬制作工具本身；
    # 模板详情页是模板库的陈列页，真工具在站首页/编辑器；离线验过全库
    # 7886 条历史条目，含 templates 路径段的仅此 1 条，0 误伤）
    "templates",
    # “featured”徽章墙页（2026-12-15 14:07 CST 轮：
    # teaappchecker.app/featured 是“被哪些目录收录”的徽章墙
    # （Directories and lists that feature Tea App Checker），
    # 真工具在站首页，徽章墙本身不是能直接用的工具，却进了
    # 热点榜第 4 条；离线验过全库 9928 条历史条目，含 featured
    # 路径段的仅此 1 条，0 误伤）
    "featured",
    # 共享对比结果页（2026-11-22 02:07 CST 轮：keepplain.com/b/... 是
    # “Codex 与 Claude 各建一个 Three.js 章鱼逃出玻璃罐”的四路对比展示页，
    # 点开是别人的会话结果展示，不是能直接用的工具；keepplain.com 首页
    # /transcript 本身是能用的会话查看工具，只拦 /b/ 路径段；离线验过
    # 全库 1176 条过门条目，只多拦这一条，0 误伤）
    "b",
    # “faq”常见问题页（2026-12-17 10:07 CST 轮：timestamp.fit/zh/faq
    # 是照片时间戳工具的常见问题页，页上无任何输入控件，真工具在
    # 站首页，却进了热点榜；离线验过全库，含 faq 路径段的仅此
    # 1 条，0 误伤）
    "faq",
    # “forum”论坛帖页（2026-12-18 12:37 CST 轮：sqlite.org/forum/
    # forumpost/... 是 SQLite WASM 构建里程碑的论坛帖，不是能直接
    # 用的工具，却进了当日归档；离线验过全库 8701 条，含 forum
    # 路径段的仅此 1 条，0 误伤）
    "forum",
}
# 文档/API 参考味路径段：链到 API 文档、开发者文档页的不是能直接用的
# 工具站本身（2026-11-18 18:37 CST 轮：readplace.com/developers 是
# “Build on the Readplace API”文档页，却进了热点榜；离线验过全库 745 条
# 过门条目，这组段只多拦 hissingkitty.com/developers 一条——也是 MCP
# 服务器介绍页，0 误伤）
DOC_PATH_SEGMENTS = {
    "developers", "developer", "api", "api-docs", "apidocs",
    "reference", "openapi", "swagger", "api.html",
    # “api.html”路径段：链到 /api.html 的是 API 文档页，不是工具本身
    # （2026-12-10 00:07 CST 轮：Ormem 链到 ormem.app/api.html，
    # 纯 API 平台落地页（curl 示例 + API key），文档路径段 "api" 够
    # 不着带 .html 后缀的写法；离线验过全库 8699 条，只多拦这一条，
    # 0 误伤）
    # “doc”路径段：链到 /doc/... 的是文档页，不是工具本身
    # （2026-11-20 03:07 CST 轮：Ufatfs 链到 fossil 仓库的
    # /ufatfs/doc/trunk/README.md；离线验过全库 940 条过门条目，
    # 只多拦这一条，0 误伤）
    "doc",
    # “quickstart”路径段：链到 /quickstart 的是文字版快速入门指南，
    # 不是能在浏览器里直接用的工具本身（2026-12-10 01:37 CST 轮：
    # Vibe 链到 astartech.ai/quickstart，浏览器实测确认页上没有输入
    # 框、上传控件或训练按钮，只有文字指南和代码示例，实际训练要去
    # 另一应用注册账号、绑支付卡、下载环境文件；离线验过全库 8713 条，
    # 过门条目里只多拦这一条，0 误伤）
    "quickstart",
}
# 注册/登录味路径段：链到注册、登录页的是账号入口，不是能在浏览器里
# 直接用的工具本身（2026-12-02 21:07 CST 轮：AlgebrixIdentity 链到
# identity.algebrix.co/signup/free 注册表单页，却进了热点榜；离线验过
# 全库 6753 条历史条目，这组段只多拦 5 条——1 条 signup、4 条
# sign-in/login，全是账号入口页，0 误伤）
AUTH_PATH_SEGMENTS = {
    "signup", "sign-up", "register", "registration",
    "create-account", "signin", "sign-in", "login", "log-in",
    # .html 后缀形（2026-12-16 06:07 CST 轮：grimoire-archiv.de/login.html
    # 登录页漏进热点榜；离线验全库 9078 条，login.html 仅命中该条与已封的
    # margeux 登录页，signup/signin/register.html 0 命中，0 误伤）
    "login.html", "signup.html", "signin.html", "register.html",
}
# 下载/安装味路径段：链到下载页、安装页、发布包、扩展页的都不是在线工具
DOWNLOAD_PATH_SEGMENTS = {
    "download", "downloads", "dl", "installer", "install", "setup",
    "releases", "release", "extension", "extensions",
}
# 安装包文件后缀：链到安装包本身的也不是在线工具
DOWNLOAD_EXTENSIONS = (
    ".exe", ".dmg", ".apk", ".msi", ".pkg", ".deb", ".rpm",
    ".appimage", ".msix", ".appxbundle", ".iso", ".cab", ".bin",
    ".zip", ".tar.gz", ".tgz",
)


_YEAR_SEG = re.compile(r"^(19|20)\d{2}([-.]\\d{1,2}([-.]\\d{1,2})?)?$")
_MONTH_SEG = {
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept",
    "oct", "nov", "dec",
}


def tool_gate(url):
    """目标链接收录判定：返回 (通过, 原因)，原因仅在不通过时有值。"""
    if not url:
        return False, "no_url"
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return False, "bad_url"
    if u.scheme not in ("http", "https"):
        return False, "bad_scheme"
    host = (u.hostname or "").lower()
    if (not host or "." not in host or host == "localhost"
            or host.endswith((".local", ".test", ".example", ".invalid"))):
        return False, "bad_host"
    if host.split(".")[0] in ("blog", "docs", "news"):
        return False, "blocked_subdomain"
    for d in BLOCKED_DOMAINS:
        if host == d or host.endswith("." + d):
            return False, "blocked_domain"
    if host in BLOCKED_EXACT:
        return False, "blocked_domain"
    if norm_link(url) in BLOCKED_URLS:
        return False, "blocked_domain"
    # Cookie 检查页（__cookie_check.html）：点开是“授权安全 Cookie”的
    # 拦截页，不是工具本身；实测 TalentRadar 的根地址本身也是这个拦截页，
    # 访客点开用不了工具（2026-11-16 晚间轮）
    if "__cookie_check" in u.path:
        return False, "cookie_check"
    # Hugging Face：模型/数据集页是仓库页（Quick start 是 pip install +
    # hf download，要下载安装才能用），一律拦；只放行 /spaces/——Spaces
    # 是能直接在浏览器里用的在线应用（2026-11-16 时间线泄漏：
    # Nano-Edge-TTS 链到 huggingface.co/drmhse/nano-edge-tts 模型页）
    if host == "huggingface.co" or host.endswith(".huggingface.co"):
        if not u.path.startswith("/spaces/"):
            return False, "blocked_domain"
    segs = [s.lower() for s in u.path.split("/") if s]
    if any(s in ARTICLE_PATH_SEGMENTS for s in segs):
        return False, "article_path"
    # "how-to-xxx" 形 slug：路径段以 how-to- 开头的几乎全是教程/指南类
    # 文章（2026-12-08 05:07 CST 轮：therawlogs.com/how-to-master-sales-
    # in-the-shortest-time 是销售长文却进了热点榜第 14 条；离线验过全库
    # 8027 条历史条目，含 how-to- 前缀段的共 56 条，只多拦这一条，其余
    # 55 条早已被其他规则拦下，0 误伤）
    if any(s.startswith("how-to-") for s in segs):
        return False, "article_path"
    # 文档/API 参考页：API 文档、开发者文档不是能直接用的工具站
    if any(s in DOC_PATH_SEGMENTS for s in segs):
        return False, "doc_path"
    # 注册/登录页：账号入口页不是能直接用的工具站
    if any(s in AUTH_PATH_SEGMENTS for s in segs):
        return False, "auth_page"
    # 日期路径（/2026/11/14/、/2023/08/20/、/2014/february.htm 等）几乎只
    # 出现在博客/新闻文章链接上；工具站首页或功能页不会用年份做路径段
    for s in segs:
        if _YEAR_SEG.match(s) or s in _MONTH_SEG:
            return False, "article_path"
    # 下载/安装：链到下载页、安装页、发布包、扩展页或安装包文件的，
    # 打开就要下载安装，不是“在网站上就能用”的工具
    if any(s in DOWNLOAD_PATH_SEGMENTS for s in segs):
        return False, "download_page"
    _path_low = u.path.lower()
    if any(_path_low.endswith(ext) for ext in DOWNLOAD_EXTENSIONS):
        return False, "download_file"
    # 文档源文件（README.md 之类的 Markdown/纯文本文件）：点开是文档
    # 内容，不是能直接用的工具站（2026-11-20 03:07 CST 轮：Ufatfs 链到
    # fossil 仓库的 README.md；离线验过全库 940 条过门条目，只拦这一条，
    # 0 误伤）
    if _path_low.endswith((".md", ".rst", ".txt")):
        return False, "doc_file"
    return True, ""


# 标题里的“要下载安装”信号（2026-11-16 用户补充：工具必须完全在网站
# 上就能用）。只拦表意明确的：下载/平台专属应用/自托管/扩展。标题里
# 明确写“免安装/无需安装/不用安装/无需下载”的，反而是在线工具，不拦。
_TITLE_EXEMPT = ("免安装", "无需安装", "不用安装", "无需下载", "不用下载",
                 "no install", "no download", "no installation",
                 "runs in your browser", "in your browser", "web-based",
                 "browser-based")
_TITLE_BLOCK_RES = [
    re.compile(p, re.IGNORECASE) for p in (
        r"download\s+(for|on|now|free)\b",
        r"\bfor\s+(windows|mac|macos|ios|android|linux|iphone|ipad)\b",
        r"\bon\s+your\s+(mac|windows|iphone|ipad|android)\b",
        r"\bon\s+(macos|windows|ios|android|linux)\b",
        # “on Mac”（如“Best volume mixer on Mac?”）：Mac 桌面应用的典型说法，
        # 网页工具标题里不会出现“on Mac”（2026-11-18 08:07 CST 轮：MacAudio；
        # 离线验过 522 条在榜条目，只拦 MacAudio 一条，0 误伤）
        r"\bon\s+mac\b",
        # “for Scoop”（如“Show HN: Gelato for Scoop”）：Scoop 是 Windows
        # 包管理器，“for Scoop”只会指给 Scoop 用的桌面包管理器/替代品，
        # 网页工具标题里不会这样写（2026-12-09 08:07 CST 轮：Gelato 已进
        # 热点榜，实测为须 PowerShell 安装的 Windows 包管理器；域名门同步
        # 封 usegelato.github.io；离线验过全库 8474 条，标题含此写法 2 条，
        # 全是同一 Gelato 产品——官网与 GitHub 仓库页（仓库页早已被拦），
        # 0 误伤）
        r"\bfor\s+scoop\b",
        # “平台 + editor/utilities”（如“Show HN: DepthField Photo – a Mac photo
        # editor that knows what you clicked”）：平台名后跟 editor 只会指
        # 该平台的原生桌面编辑器，网页版编辑器标题里不会这样写；“Mac photo
        # editor”中间隔了 photo，另加一条“平台 + 一词 + editor/utilities”（2026-12-04
        # 00:07 CST 轮：DepthField Photo 已进热点榜，浏览器实测确认为 Mac
        # 桌面修图应用——"run on your Mac"、Core ML/Apple Neural Engine、
        # 14 天试用后一次性买断；域名门同步封 depthfield.photo；离线验过
        # 全库 7014 条，第二条只多拦 DepthField 这一条，0 误伤）
        r"\b(mac|macos|windows|ios|android|linux)\s+"
        r"(app|assistant|client|software|version|edition|dictation|editor|utilities|utility)\b",
        # “平台 + antivirus”（如“lean Windows antivirus beside
        # Defender”）：平台名后跟 antivirus 只会指该平台的原生杀毒
        # 软件，须下载安装；在线病毒扫描类网页工具标题不带平台名
        # （2026-12-14 08:07 CST 轮：Eidon Argus 已进热点榜；离线
        # 验过全库 9596 条，标题含 antivirus 仅本条，0 误伤；
        # 域名门同步封 eidonlabsinc.com）
        r"\b(mac|macos|windows|ios|android|linux)\s+anti-?virus\b",
        # “平台 + 一词 + editor/utilities”（如“Show HN: DepthField Photo – a
        # Mac photo editor that knows what you clicked”、“Offline,
        # one-time-purchase Windows privacy utilities”）：平台名后隔一词
        # 跟 editor/utilities 只会指该平台的原生桌面编辑器/工具套件，网页版
        # 编辑器标题里不会这样写；2026-12-04 04:37 CST 轮：KestrelLock 已进
        # 热点榜，浏览器实测确认为 Windows 桌面隐私工具套件——“100% Offline
        # Windows Utilities”、一次性买断 $1.99–$149；域名门同步封
        # kestrellock.com；离线验过全库 7060 条，只多拦 KestrelLock 这一条，0 误伤
        r"\b(mac|macos|windows|ios|android|linux)\s+\w+\s+(editor|utilities|utility)\b",
        # “平台 + 一词 + player/recorder”（如“Show HN: Polylute – Open-source
        # Android music player”、“Show HN: Wrap – Mac screen recorder”）：
        # 平台名后隔一词跟 player/recorder 只会指该平台的原生播放器/录制
        # 应用，网页版播放器/录制工具标题里不会这样写；2026-12-05 02:07
        # CST 轮：Polylute 已进热点榜，浏览器实测确认为 Android 音乐播放
        # 器下载落地页——“Download APK”、Play Store 尚未上线；同轮 Wrap
        # 虽被实测拦住未进榜，标题同样漏网；域名门同步封 polylute.app；
        # 离线验过全库 7329 条，只多拦 Polylute、Wrap 与 S Recorder
        #（GitHub 仓库页、域名门已拦）3 条，0 误伤
        r"\b(mac|macos|windows|ios|android|linux)\s+\w+\s+(player|recorder)\b",
        # “Mac Mini 应用”（如“Build native Mac Mini apps”）：“Mac Mini”
        # 中间隔了 Mini，上面那条拦不住；Mac Mini 只能指苹果硬件，网页工具
        # 标题里不会出现（2026-11-17 02:40 CST 轮：View）
        r"\bmac\s+mini\b",
        # “Native + 平台”（如“Native macOS mechanical keyboard sound
        # app”）：“native”后跟平台名只会指原生桌面/手机应用，网页工具
        # 标题里不会这样写；KeyTone 的“macOS”后跟的是 mechanical、
        # 不是 app 类词，上面那条拦不住（2026-12-02 20:07 CST 轮；
        # 离线验过全库 6742 条，只多拦 SwiphtNum、AgentDE、Shotbox、
        # Nox、KeyTone 5 条桌面应用，0 误伤）
        r"\bnative\s+(macos|mac|windows|ios|android|linux)\b",
        # “Offline + 平台”（如“Offline iOS/iPadOS FSRS-6 flashcards”）：
        # “离线”后跟平台名只会指原生桌面/手机应用（离线能力是原生应用的
        # 卖点，网页工具标题里不会这样写）；RivetCards 的“iOS/iPadOS”
        # 后跟的是 FSRS-6、不是 app 类词，上面那条拦不住（2026-12-03
        # 10:07 CST 轮，RivetCards 已进热点榜；离线验过全库 6827 条，
        # 只多拦 PhotoPills 记账 iPhone 应用、zhenzhu.app 离线 macOS
        # 词典、oozoofrog 离线 iOS/Mac 阅读器、DayWheel 离线 Mac 菜单栏
        # 应用、RivetCards 5 条原生应用，0 误伤）
        r"\boffline\s+(ios|ipados|iphone|ipad|android|macos|mac|windows)\b",
        # “(<N MB RAM)”（如“Custom Windows Touchpad Flows in Rust (<4MB
        # RAM)”）：标题里报内存占用只会是原生桌面/手机应用的卖点，网页
        # 工具标题里不会出现；2026-12-07 18:07 CST 轮：Touchpad Gesture
        # 已进当日归档，浏览器实测确认为 Windows 桌面应用（Microsoft
        # Store 下载）；离线验过全库 7886 条，只多拦这一条，0 误伤
        r"\(\s*<\d+\s*(mb|gb)\s+ram\s*\)",
        # “guides for learning”（如“interactive guides for learning to
        # draw”）：标题明说是学习指南/教程，站本身是课程内容、不是拿来
        # 做事的工具，按“不收文章/教程”拦；2026-12-07 18:07 CST 轮：
        # Headstart 已进热点榜，浏览器实测确认为学画画互动教程站；
        # 离线验过全库 7886 条，只多拦这一条，0 误伤
        r"\bguides?\s+for\s+learning\b",
        # “low-poly version of”（如“Low-Poly Version of Helsinki”）：
        # 标题明说是某地的低多边形 3D 复刻，是只能看的可视化演示、不
        # 是能用的工具；2026-12-07 18:07 CST 轮：该条已进热点榜第 1
        # 位，浏览器实测时站还返回 500；离线验过全库 7886 条，只多拦
        # 这一条，0 误伤
        r"\blow-poly\s+version\s+of\b",
        # “a model that”（如“a model that hides private data before an AI
        # reads it”）：标题明说产品本身是个模型，是模型/API 落地页、站
        # 上没有能直接用的工具；注意“in your browser”等豁免在匹配前已
        # 优先放行，在浏览器里能直接玩的模型工具不受影响；2026-12-07
        # 18:07 CST 轮：Opami Protect 已进热点榜，浏览器实测确认为模型
        # + API（"Can I use it without writing code? Not yet"）；离线验过
        # 全库 7886 条，只多拦这一条，0 误伤
        r"\ba\s+model\s+that\b",
        # “recommendation API”（如“an anime semantic discovery and
        # recommendation API”）：标题明说产品本身是个推荐 API，是 API
        # 落地页、站上没有能直接用的工具；2026-12-09 01:07 CST 轮：
        # AAR 已进当日归档，browser.open 实测确认为托管 API + MCP
        # 服务器；离线验过全库 8401 条，只多拦这一条，0 误伤
        r"\brecommendation\s+api\b",
        # “one API”（如“one API for image and video models”）：标题
        # 明说产品本身是统一 API 接口，是面向开发者的 API 平台、
        # 站上没有能直接用的工具；2026-12-19 02:37 CST 轮：
        # Pixel Router 已进热点榜，实测确认为 API + MCP 平台；
        # 离线验过全库 8697 条，标题含 one API 共 3 条，全是
        # API 平台，0 误伤
        r"\bone\s+api\b",
        r"\b(desktop|mobile)\s+(app|application|version|edition|client|software)\b",
        # “任务栏”（如“lyrics in your taskbar”）：任务栏是 Windows 桌面
        # 专属概念，网页工具标题里不会出现（2026-11-17 03:00 CST 轮：Lirico）
        r"\btaskbar\b",
        # “menu bar”（如“macOS menu bar system monitor”）：菜单栏是
        # macOS 桌面专属概念，标题带 menu bar 的都是须下载安装的桌面
        # 应用，网页工具标题里不会出现（2026-12-14 14:37 CST 轮：
        # OS X Stats Nano 已进当日时间线，搜索实测确认须下载 DMG 或
        # Homebrew 安装；离线验过全库 9693 条，标题含 menu bar 共
        # 21 条，全是桌面应用，0 误伤；域名门同步封
        # hefeicoder.github.io）
        r"\bmenu\s*bar\b",
        # “Mac notch / MacBook notch”（如“from the Mac notch”）：
        # 刘海区是 MacBook 桌面专属概念，标题带 mac/macbook notch
        # 的都是须下载安装的桌面应用，网页工具标题里不会出现
        # （2026-12-14 23:37 CST 轮：DevBeacon 已进热点榜，
        # browser.open 实测为下载 ZIP 安装的 macOS 应用；离线验过
        # 全库 9781 条，标题含 mac/macbook notch 共 4 条，全是
        # Mac 刘海桌面应用，0 误伤，音频 notch 工具不受影响）
        r"\b(mac|macbook)\s+notch\b",
        r"\b\w+\s+desktop\b",
        r"\bapp\s+store\b",
        r"\bgoogle\s+play\b",
        r"\b(chrome|firefox|edge|safari|browser|vscode)\s+extension\b",
        # “in VS Code”（如“Papers, executable notes, and manuscripts in
        # VS Code”）：标题明说产品运行在 VS Code 里，是编辑器扩展/插件，
        # 不是浏览器里能直接用的工具；只拦“in VS Code”，不拦“for VS
        # Code”（后者可能是面向 VS Code 用户的网页工具，如代码片段生成器）
        # （2026-12-06 09:37 CST 轮：LabShelf 已进热点榜；离线验过全库
        # 7547 条，只多拦本条与另一条 VS Code 扩展，0 误伤）
        r"\bin\s+vs\s*code\b",
        # 用户脚本（如“Browser Userscript”）：须先装 Tampermonkey 等脚本
        # 管理器扩展才能用，不是浏览器里能直接用的工具，与浏览器扩展
        # 同类处理（2026-11-30 20:07 CST 轮：MS Teams 主题替换用户脚本
        # 混入热点榜；离线验过全库 2387 条过门条目，只多拦这一条，0 误伤）
        r"\buserscript\b",
        r"\buser\s*script\b",
        # 插件（如“Claude Code plugin”）：插件要装进宿主应用里才能用，
        # 不是“在网站上就能用”的工具（2026-11-17 03:37 CST 轮：Chisle）
        r"\bplugin\b",
        r"插件",
        # MCP 服务器（如“An MCP server for searching …”）：MCP 服务器要接
        # MCP 客户端才能用，官网只是服务地址与接入手册，浏览器里没有能直接
        # 用的工具本身；域名门同步封 agentsinthewild.co
        # （2026-11-17 20:07 CST 轮：Agents in the Wild）
        r"\bmcp\s+server\b",
        # “API and MCP”（如“Built a cheap and fast YouTube transcription
        # API and MCP”）：标题明说产品是 API + MCP 服务，要写代码或接 MCP
        # 客户端才能用，链到的也是 API 落地页而非浏览器里能直接用的工具；
        # 注意 getyoutubetext.com 根地址本身是能直接用的转录工具，只拦
        # 标题，不封域名（2026-11-21 19:37 CST 轮：该条已进热点榜；离线验过
        # 全库 3834 条在库条目，只多拦这一条，0 误伤）
        r"\bapi\s+and\s+mcp\b",
        r"\bmcp\s+and\s+api\b",
        # “Job Board”（如“Job Board for Data Engineers”）：招聘信息目录站，
        # 访客只能浏览职位列表、点出站外投递，站上没有能直接用的工具；同已封
        # 的 jobswithpay.com、remotejobsrock.com、getdataengineeringjobs.com
        # （2026-11-24 03:07 CST 轮：该条已进热点榜；离线验过全库 4423 条
        # 在库条目，只多拦这 3 条招聘版，0 误伤）
        r"\bjob\s+board\b",
        # 邮件课程（如“MIT's How to Make (Almost) Anything as a 100-day
        # email course”）：填邮箱后每天收课，站上没有能直接用的工具；
        # 域名门同步封 htmaa.clarkdinnison.com
        # （2026-11-19 00:07 CST 轮：MIT 邮件课程进了热点榜）
        r"\bemail\s+course\b",
        r"邮件课程",
        # 时事新闻站（如“Wikipedia Current Event Portal as an Actual
        # Newspaper”）：站本身就是新闻内容（报纸版式呈现维基百科时事），
        # 不是能用的工具；只拦“current event(s)”这一表意明确的说法，
        # 不拦 newspaper——Daily Scribe 是给 Kindle 生成日报的工具，
        # 标题也带 newspaper（2026-11-20 09:37 CST 轮：wikinews-rss
        # 已进热点榜；离线验过 3519 条在库条目，只拦这一条，0 误伤）
        r"\bcurrent events?\b",
        r"时事新闻",
        # “News Daily”（如“Show HN: AI News Daily – What shipped in AI
        # today”）：站本身是 AI 新闻日报/博客（Blog + Newsletter，全是
        # 文章列表），不是能直接用的工具；只拦“news daily”这一表意明确
        # 的说法，不拦单独的 news 或 daily；2026-12-05 02:07 CST 轮：
        # AI News Daily 已进热点榜，浏览器实测确认为新闻站；域名门同步封
        # ai.bl0ggers.com；离线验过全库 7329 条，只多拦这一条，0 误伤
        r"\bnews\s+daily\b",
        # CLI / 命令行工具（如“a refactoring CLI for coding agents”）：
        # 要下载安装才能用，不是“在网站上就能用”的工具
        # （2026-11-16 22:00 轮：Claktor）
        r"\bcli\b",
        # 自托管：除 self-hosted / self hosted 外，还有“(self) hosted”
        # 这种带括号的写法（2026-11-16 22:00 轮：Ivy）
        r"\bself[\)\s\-]*hosted\b",
        # “self-hostable”（如“Show HN: gh-stats – one self-hostable SVG
        # card for a GitHub profile README”）：自托管的另一种说法，功能
        # 要自己托管才能用，不是“在网站上就能用的工具”
        # （2026-11-30 21:37 CST 轮：gh-stats 已进当日时间线；离线验过
        # 全库 6048 条在库条目，只拦这一条，0 误伤；域名门同步封
        # gh-stats.com）
        r"\bself[\s\-]*hostable\b",
        # “SDK”（如“Show HN: Nylon Robotics SDK (Baremetal on Pi,
        # Linux-Free)”）：软件开发包要下载安装、写代码接入才能用，不是
        # “在网站上就能用的工具”
        # （2026-11-30 21:37 CST 轮：Nylon 已进热点榜第 9 条；离线验过
        # 全库 6048 条在库条目，只拦这一条，0 误伤；域名门同步封
        # nylon.grandtheorem.com）
        r"\bsdk\b",
        # “framework”（如“Show HN: Look – Minimalistic CSS Framework”）：
        # 代码框架/库要下载安装、集成进自己项目才能用，官网只是演示与
        # 文档站，不是点开能直接用的工具；标题带“runs in your browser”
        # 等豁免词的浏览器内框架演练场不拦
        # （2026-12-03 07:37 CST 轮：Look 已进热点榜第 3 条，浏览器实测
        # 确认整页是框架样式演示与文档；离线验过全库 6896 条在库条目、
        # 2353 条过门条目，新拦 5 条全是代码框架/库（Look、Solarian、
        # Kibi、LbDMF、Fleetlayer），0 误伤；域名门同步封
        # box2unlock.github.io）
        r"\bframework\b",
        # 游戏 mod（如“a Factorio mod for GPU nerds”）：mod 要下载安装到游戏
        # 里才能用，不是“在网站上就能用”的工具；域名门同步封 mods.factorio.com
        r"\bmod\b",
        # 编程语言（如“Show HN: Tyrus – TypeScript Syntax. Rust Semantics.
        # Programming Language”）：语言工具链要下载安装才能用，链到的官网
        # 只是文档站；浏览器里直接用的在线 Playground 另有子域地址，标题带
        # “runs in your browser”等豁免词时不拦（2026-11-16 23:30 轮：Tyrus）
        r"\bprogramming language\b",
        # hypervisor（如“Show HN: NOS x86-64 hypervisor, written in Rust”）：
        # 虚拟机监控程序是装到裸机服务器上的基础设施，不是能在浏览器里直接
        # 用的工具；域名门同步封 nos-os.tech（2026-11-17 07:00 轮：NOS）
        r"\bhypervisor\b",
        # 文件系统（如“Show HN: Ufatfs: Unix overlay file system for
        # VFAT/exFAT”）：文件系统是装到操作系统里的系统软件，要下载安装
        # 才能用，不是能在浏览器里直接用的工具；标题带“in your browser”
        # 等豁免词时不拦（2026-11-20 03:07 CST 轮：Ufatfs 混入热点榜；
        # 离线验过全库 940 条过门条目，只拦这一条，0 误伤；域名门同步封
        # fossil.chungy.name）
        r"\bfile\s?system\b",
        # 个人作品集主页（如“My developer portfolio with an interactive
        # terminal”）：点开是自我介绍和服务列表，不是能用的工具；只拦
        # 表意明确的“作品集主页”说法，不拦 portfolio tracker 之类的工具
        # （2026-11-16 晚间轮：yashnandvana.in）
        r"\bmy\s+developer\s+portfolio\b",
        r"\bdeveloper\s+portfolio\b",
        r"\bportfolio\s+(website|site|page)\b",
        # “3D portfolio”（如“Show HN: Next.js 3D portfolio with idle
        # WebGL”）：3D 作品集主页是个人展示站，不是能用的工具；“3D
        # portfolio”这种说法在工具标题里不会出现，只拦这一明确说法，
        # 不拦 portfolio tracker 之类的工具（2026-12-06 05:37 CST 轮：
        # Deepak Chauhan 个人作品集混入热点榜第 2 名；离线验过全库
        # 7534 条，只拦 Deepak 这一条与 chitown26.com 的另一条 3D 个人
        # 作品集，0 误伤）
        r"\b\d+d\s+portfolio\b",
        r"个人作品集",
        r"下载.{0,6}(windows|mac|ios|安卓|苹果|桌面|电脑|手机)",
        r"(windows|mac|macos|ios|安卓|苹果)版",
        r"在\s*(iphone|ipad|安卓|苹果手机|手机)\s*上",
        r"桌面版|桌面应用|客户端|浏览器扩展|浏览器插件|应用商店|免费下载",
        r"自托管",
        r"下载安装|下载.{0,4}安装",
        # 抽奖/赠送推广页（如“Free Plus Friday – first 3 sign-ups each
        # Friday get a year of Plus free”）：前 N 名注册送一年会员，是推广
        # 活动页，不是能直接用的工具；只拦“前 N 名…得…免费”这种表意明确
        # 的抽奖说法（2026-11-22 02:07 CST 轮：NovaBuddy 混入热点榜；
        # 离线验过全库 1176 条过门条目，只拦这一条，0 误伤）
        r"\bfirst\s+\d+\b.*\bget\b.*\bfree\b",
        # 纯游戏的明确说法（如“a pseudo-3D arcade racer”）：
        # arcade racer / racing game 都是游戏类型自述，网页工具标题里
        # 不会出现；arcade game 同理
        # （2026-11-22 01:07 CST 轮：TEB RUN 街机赛车纯游戏混入热点榜；
        # 离线验过全库 4119 条在库条目，arcade racer 只拦 TEB RUN 一条、
        # racing game 只拦已封域名的 outpostracer 一条、arcade game 0 条，
        # 0 误伤）
        r"\barcade racer\b",
        # “arcade drift”（如“300 km/h browser arcade drift demo”）：
        # 街机漂移是赛车游戏类型自述，网页工具标题里不会出现；裸
        # drift 不拦（配置漂移类工具常见）（2026-12-13 12:07 CST
        # 轮：Apex Drift Zero 混入热点榜；离线验过全库 9493 条，
        # 只拦这一条，0 误伤；链接门同步封 apexdriftzero.com）
        r"\barcade drift\b",
        r"\barcade game\b",
        r"\bracing game\b",
        # “artillery game”（如“Show HN: Summit Smash a turn based
        # artillery game in the browser”）：炮兵对射游戏的类型自述，网页
        # 工具标题里不会出现
        # （2026-12-07 07:37 CST 轮：Summit Smash 回合制炮兵游戏混入
        # 热点榜，browser.open 实测确认是纯游戏（瞄准开火、买火药、
        # 收税治国）；离线验过全库 7719 条，只拦这一条，0 误伤；
        # 域名门同步封 games123.net）
        r"\bartillery game\b",
        # “city builder game”（如“Show HN: Building an ancient city
        # builder game”）：城市建造游戏的类型自述，网页工具标题里不会出现
        # （2026-11-30 03:07 CST 轮：Tiberava 古代城市建造游戏混入热点榜；
        # 离线验过全库 5849 条在库条目，只拦这一条，0 误伤）
        r"\bcity builder game\b",
        # 纯游戏的明确说法（如“a browser game”“a daily tile puzzle”）：
        # browser game / tile puzzle 都是游戏类型自述，网页工具标题里
        # 不会出现
        # （2026-11-23 09:37 CST 轮：Show HN 两条纯游戏混入热点榜——
        # 80 年代 Skyrim 风浏览器游戏 thanes-quest 与每日 tile puzzle
        # Lotlark；离线验过全库 4182 条在库条目，browser game 命中 12 条、
        # 过门条目中 6 条全是纯浏览器游戏、0 误伤；tile puzzle 只拦
        # Lotlark 一条，0 误伤）
        r"\bbrowser game\b",
        r"\btile puzzle\b",
        # “puzzle game”（如“Show HN: I built a laser puzzle game …”）：
        # 解谜游戏的明确说法，网页工具标题里不会出现
        # （2026-11-24 08:37 PST 轮：Laser Grid 激光解谜纯游戏混入热点榜；
        # 离线验过全库 4755 条在库条目，命中 7 条全是纯解谜游戏，0 误伤；
        # 链接门同步封 lasergrid.app）
        r"\bpuzzle game\b",
        # “deduction puzzle(s)”（如“Dark Agents – Logic deduction
        # puzzles”）：推理谜题的明确说法，纯游戏，网页工具标题里
        # 不会出现（2026-12-15 21:07 CST 轮：Dark Agents 混入热点
        # 榜；离线验过全库 9917 条，命中 2 条全是纯解谜游戏，
        # 0 误伤；链接门同步封 playdarkagents.com）
        r"\bdeduction puzzles?\b",
        # “soccer clone”（如“Matchday '96 – Sensible World of Soccer
        # clone for the web”）：足球游戏复刻的明确说法，纯游戏，
        # 网页工具标题里不会出现（2026-12-16 00:37 CST 轮：
        # Matchday '96 混入热点榜；离线验过全库 9652 条，只拦这
        # 一条，0 误伤；链接门同步封 matchday96.surge.sh）
        r"\bsoccer clone\b",
        # “mini-game / mini game”（如“Show HN: Borderdraw (Web
        # Mini-Game)”）：小游戏的明确说法，网页工具标题里不会出现
        # （2026-11-23 16:07 CST 轮：Borderdraw 混入当日时间线；离线验过
        # 全库 4287 条在库条目，只拦这一条，0 误伤；域名门同步封 crux.quest）
        r"\bmini[\s\-]?game\b",
        # “flash game”（如“Show HN: My computer was too slow to run this
        # Flash game, so I decompiled it”）：Flash 游戏的明确说法，网页
        # 工具标题里不会出现
        # （2026-11-24 07:07 CST 轮：该条已进热点榜；离线验过全库 4453 条
        # 在库条目，只拦这一条，0 误伤；链接门同步封 anduil.neocities.org/n）
        r"\bflash game\b",
        # “otome game”（如“Show HN: Isekai Boys – a free browser otome
        # game with over 100 love interests”）：乙女恋爱游戏的类型自述，
        # “browser otome game”里 browser 与 game 之间隔了 otome，旧的
        # browser game 规则拦不住；网页工具标题里不会出现
        # （2026-11-27 08:07 CST 轮：Isekai Boys 已进热点榜；离线验过
        # 全库 5313 条在库条目，只拦这一条，0 误伤；链接门同步封 i.0oat.com）
        r"\botome game\b",
        # “stealth game”（如“Show HN: Flokk Hunter – a browser stealth
        # game about surveillance cameras”）：潜行游戏的类型自述，网页
        # 工具标题里不会出现
        # （2026-11-28 12:07 CST 轮：Flokk Hunter 纯浏览器潜行游戏混入
        # 热点榜；离线验过全库 5520 条在库条目，只拦这一条，0 误伤；
        # 链接门同步封 www.zeitgames.com/games/flokk-hunter）
        r"\bstealth game\b",
        # “racer”（如“Show HN: Paper Sky Rally – a multiplayer paper-plane
        # racer in the browser”）：赛车/竞速游戏的明确说法，网页工具标题里
        # 不会出现
        # （2026-11-27 23:07 CST 轮：Paper Sky Rally 纯纸飞机竞速游戏混入
        # 热点榜；离线验过全库 5459 条在库条目，标题命中 3 条全是纯竞速游戏
        # （Wipeout 风格迷你赛车、TEB RUN 街机赛车、Paper Sky Rally），0 误伤；
        # 链接门同步封 paperskyrally.com）
        r"\bracer\b",
        # “mmorpg”（如“Show HN: Browser MMORPG on Go and SQLite”）：大型
        # 多人在线角色扮演游戏就是纯游戏，网页工具标题里不会出现
        # （2026-12-11 03:37 CST 轮：Modak Online 浏览器 MMORPG 混入
        # 热点榜；离线验过全库 9007 条在库条目，只拦这一条，0 误伤；
        # 链接门同步封 modakmmo.com）
        r"\bmmorpg\b",
        # “backgammon”（如“Show HN: A free browser backgammon club,
        # gnubg's net under the hood”）：西洋双陆棋就是棋类游戏，网页工具
        # 标题里不会出现
        # （2026-11-28 04:37 CST 轮：The Velvet Point 纯双陆棋游戏混入
        # 热点榜；离线验过全库 5499 条在库条目，只拦这一条，0 误伤；
        # 域名门同步封 spawn.co）
        r"\bbackgammon\b",
        # “solitaire”（如“Spider Solitaire World”）：纸牌接龙就是纸牌游戏，
        # 网页工具标题里不会出现
        # （2026-11-28 15:37 CST 轮：Spider Solitaire World 纯蜘蛛纸牌游戏
        # 混入热点榜；离线验过全库 5577 条在库条目，只拦这一条，0 误伤；
        # 域名门同步封 spidersolitaireworld.com）
        r"\bsolitaire\b",
        # “word game”（如“Show HN: Lettersmash Word Game”）：单词游戏的
        # 明确说法，网页工具标题里不会出现
        # （2026-11-30 03:37 CST 轮：Lettersmash 单词游戏混入热点榜；
        # 离线验过全库 5857 条在库条目，标题命中 3 条全是纯单词游戏
        # （Crabble、Lexis World、Lettersmash），0 误伤；
        # 链接门同步封 lettersmash.app）
        r"\bword game\b",
        # “card game”（如“Euchre Online Card Game”）：纸牌游戏的明确
        # 说法，网页工具标题里不会出现
        # （2026-11-30 20:07 CST 轮：Euchre 在线纸牌游戏混入热点榜；
        # 离线验过全库 6031 条在库条目，只拦这一条，0 误伤；
        # 域名门同步封 euchreonlinecardgame.com）
        r"\bcard game\b",
        # “slot game”（如“Show HN: Node Spin – a slot game of Node
        # anagrams and their GitHub stars”）：老虎机游戏的明确说法，
        # 网页工具标题里不会出现
        # （2026-12-14 02:07 CST 轮：Node Spin 纯游戏混入热点榜；离线
        # 验过全库 9583 条在库条目，只拦这一条，0 误伤；链接门同步封
        # haktandilber.github.io/nodespin）
        r"\bslot game\b",
        # “inspired game”（如“Show HN: Apogee, Star Wars inspired
        # game in 2 hours”）：标题自认是某 IP 启发的游戏，网页工具
        # 标题里不会出现
        # （2026-12-14 18:07 CST 轮：Apogee 纯游戏混入热点榜第 6
        # 名；离线验过全库 9725 条在库条目，只拦这一条，0 误伤；
        # 链接门同步封 apogee-sim.vercel.app）
        r"\binspired game\b",
        # “guesser”（如“daily street guesser”）：猜谜/竞猜游戏的
        # 明确说法，网页工具标题里不会出现
        # （2026-12-14 18:07 CST 轮：GTA 6 每日猜街道游戏混入热点
        # 榜第 5 名；离线验过全库 9725 条在库条目，只拦这一条，
        # 0 误伤；链接门同步封 gta6streets.com）
        r"\bguesser\b",
        # “bingo”（如“2027 Bingo”）：宾果就是宾果游戏，宾果卡制作器
        # 做的也是游戏卡，网页工具标题里不会出现
        # （2026-12-08 15:37 CST 轮：2027 Bingo 混入当日时间线；离线
        # 验过全库 8219 条在库条目，命中 5 条全是宾果游戏/宾果卡制作器
        # （BingoBloom、Fill My Bingo、Get Bingo Card、2027 Bingo with
        # Friends、2027 Bingo），0 误伤；域名门同步封 2027bingo.app）
        r"\bbingo\b",
        # “chess puzzle”（如“Show HN: ChessTopia – Polytopia-like
        # strategy, chess puzzles conquer the map”）：象棋解谜/棋盘策略
        # 游戏的明确说法，网页工具标题里不会出现
        # （2026-11-30 03:37 CST 轮：ChessTopia 纯策略棋盘游戏混入
        # 热点榜；离线验过全库 5857 条在库条目，只拦这一条，0 误伤；
        # 链接门同步封 lusob.github.io/chesstopia）
        r"\bchess puzzles?\b",
        # “platformer”（如“Show HN: Moon Quest – pixel space platformer
        # in one HTML file”）：平台跳跃游戏的类型自述，网页工具标题里
        # 不会出现
        # （2026-11-30 15:07 CST 轮：Moon Quest 像素太空平台游戏混入
        # 当日时间线；离线验过在榜条目，只拦这一条，0 误伤；
        # 链接门同步封 cyberhx-spacectf.vercel.app）
        r"\bplatformer\b",
        # “audiobook”（如“Show HN: Free audiobook and eBook with the story
        # of recent discoveries in math”）：有声书本身是音频内容，不是能
        # 直接用的工具，网页工具标题里不会出现
        # （2026-11-28 04:37 CST 轮：After Proof 有声书/电子书混入热点榜；
        # 离线验过全库 5499 条在库条目，只拦这一条，0 误伤；链接门同步封
        # labs.opentangle.com/after-proof）
        r"\baudiobook\b",
        # “a game about …”（如“Show HN: End User, a game about smuggling
        # AI chips past export controls”）：标题自认是游戏，网页工具标题里
        # 不会出现
        # （2026-11-25 09:07 CST 轮：End User 混入热点榜；离线验过全库
        # 4831 条在库条目，只拦这一条，0 误伤；链接门同步封 enduser.fun）
        r"\ba game about\b",
        # “(Game)”后缀（如“Show HN: Spot the Typo (Game) – …”）：标题自带
        # “(Game)”是作者自认游戏的明确标记，网页工具标题里不会出现
        # （2026-11-29 02:37 CST 轮：Spot the Typo 已进热点榜；离线验过
        # 全库 5662 条在库条目，命中 2 条全是纯游戏（Spot the Typo、
        # Everything Is Outdated），0 误伤；链接门同步封
        # headlineredline.com/spot-the-typo）
        r"\(game\)",
        # “GeoGuessr”（如“Show HN: GeoGuessr for Celebrity Gossip”）：
        # 标题提到 GeoGuessr 就是猜图游戏或其克隆，网页工具标题里不会出现
        # （2026-11-25 09:07 CST 轮：Where Celebs Go 混入热点榜；离线验过
        # 全库 4831 条在库条目，只拦这一条，0 误伤；链接门同步封
        # wherecelebsgo.com/games）
        r"\bgeoguessr\b",
        # “guess a/the …”（如“Show HN: Guess a London bus route or a
        # World River from its shape on the map”）：猜谜/竞猜游戏的明确
        # 说法，网页工具标题里不会出现
        # （2026-11-29 00:07 CST 轮：StreetChallenge 猜公交线路/世界河流
        # 混入热点榜，浏览器实测确认是每日地图竞猜纯游戏；离线验过全库
        # 5648 条在库条目，命中 6 条全是纯竞猜游戏（另 5 条是 Askingprice
        # 猜价、EarthChasers 猜地点、Infoboxing 猜维基条目、Distroguess
        # 猜分布形态、Matinee 猜电影年份，其中 Matinee 已被域名门封禁），
        # 0 误伤；在榜条目新拦 5 条；链接门同步封
        # guess.streetchallenge.uk）
        r"\bguess\s+(a|an|the)\b",
        # “daily … puzzle(s)”（如“Show HN: NYT style daily word/logic
        # puzzle”）：每日解谜是 NYT Wordle 类纯游戏的明确说法，网页工具
        # 标题里不会出现
        # （2026-11-25 09:07 CST 轮：ClusterBust 混入热点榜；离线验过全库
        # 4831 条在库条目，命中 7 条全是每日解谜纯游戏，0 误伤；链接门同步
        # 封 clusterbust.com；2026-12-02 18:07 CST 轮：Elementile“daily
        # word puzzles”复数漏网，规则改 puzzles? 兜复数；离线验过全库
        # 6729 条在库条目，命中 12 条，新增命中 2 条全是每日解谜纯游戏
        # （Elementile、Venndetta，后者链接门已封），0 误伤；链接门同步
        # 封 elementile.netlify.app）
        r"\bdaily\b.{0,40}\bpuzzles?\b",
        # “API key for …”（如“One OpenAI-compatible API key for many
        # LLMs”）：标题明说产品是给调用方用的 API key，不是浏览器里能直接
        # 用的工具；只拦“API key for”这一表意明确的说法，不拦“API key
        # generator”这类密钥生成工具（2026-11-23 16:07 CST 轮：
        # Modelflare 混入当日时间线；离线验过全库 4287 条在库条目，只拦
        # 这一条，0 误伤；域名门同步封 modelflare.dev）
        r"\bapi\s+key\s+for\b",
        # “RPG”（如“Show HN: Far Worlds, a co-op voxel RPG that runs in
        # the browser”）：角色扮演游戏的类型自述，网页工具标题里不会出现
        # （2026-11-28 09:07 CST 轮：Far Worlds 已进热点榜；离线验过
        # 全库 5512 条在库条目，命中 2 条全是纯游戏（Far Worlds 体素
        # RPG、求职主题 RPG），0 误伤；链接门同步封 farworlds.com/play）
        r"\brpg\b",
        # “interactive guide”（如“Show HN: Machinery Learning – an
        # interactive guide to how LLMs work”）：交互式指南是分章讲解的
        # 阅读内容，不是能直接用的工具，网页工具标题里不会出现
        # （2026-11-28 19:07 CST 轮：Machinery Learning 已进热点榜第 1
        # 条，浏览器实测确认是指南站；离线验过全库 5612 条在库条目，命中
        # 3 条全是交互式指南（另两条是 What is localhost? 与 Scalar
        # codebook quantization 博客文，均未在榜），在榜条目只多拦这一条，
        # 0 误伤；域名门同步封 machinerylearning.eu）
        r"\binteractive guide\b",
        # “N chapters”（如“Free system design guide (49 chapters, 4
        # languages)”）：标题报章节数只会是分章指南/课程，是阅读型学习
        # 内容不是能直接用的工具，网页工具标题里不会出现
        # （2026-12-10 01:07 CST 轮：DesignDrills 已进热点榜第 2 条，
        # 浏览器实测确认是 49 章系统设计指南站；离线验过全库 8713 条在库
        # 条目，只多拦这一条，0 误伤；域名门同步封 designdrills.pages.dev）
        r"\b\d+\s+chapters\b",
        # “interactive course”（如“Show HN: A free interactive course on
        # AI agent governance”）：互动课程是教学内容不是能直接用的工具，
        # 网页工具标题里不会出现
        # （2026-11-28 19:07 CST 轮：该条已进当日时间线；离线验过全库
        # 5612 条在库条目，只拦这一条，0 误伤；域名门同步封
        # studio.sinapsdata.com.br）
        r"\binteractive course\b",
        # “open source course”（如“Show HN: Started open source course
        # for DevOps engineers with open governance”）：开源课程是教学内容
        # 不是能直接用的工具，网页工具标题里不会出现；不用裸 course——
        # 课程规划类工具标题里也可能出现 course
        # （2026-11-28 19:07 CST 轮：damn.academy 已进热点榜第 4 条，
        # 浏览器实测确认是学习平台；离线验过全库 5612 条在库条目，只拦
        # 这一条，0 误伤；域名门同步封 damn.academy）
        r"\bopen source course\b",
        # “purity test”（如“Rice Purity Test Average Score”）：纯洁度测试
        # 是问卷/人格测试，答题得一个分数，不是拿来做事的工具，网页工具
        # 标题里不会出现
        # （2026-12-08 03:37 CST 轮：Rice Purity Test 已进热点榜，
        # browser.open 实测确认是 100 题问卷测试站；离线验过全库 8012 条，
        # 只多拦这一条，0 误伤；域名门同步封 puritytestlab.com）
        r"\bpurity\s+test\b",
        # “sim games”（如“Show HN: Slop sim games for learning stuff”）：
        # 模拟游戏是游戏类型自述，网页工具标题里不会出现
        # （2026-12-08 03:37 CST 轮：BLACKMETAL 工程模拟游戏目录已进
        # 时间线，browser.open 实测确认全站是游戏；离线验过全库 8012 条，
        # 只多拦这一条，0 误伤；域名门同步封 blackmetal.tech）
        r"\bsim\s+games?\b",
        # “front page for”（如“a Techmeme-style front page for deals
        # trending on X”）：标题自认是某类内容的前页/聚合页，是资讯聚合
        # 不是能直接用的工具，网页工具标题里不会这样写
        # （2026-12-08 03:37 CST 轮：TopX.deals 折扣聚合前页已进时间线，
        # browser.open 实测确认是 X 折扣帖聚合；离线验过全库 8012 条，
        # 只多拦这一条，0 误伤；域名门同步封 topx.deals）
        r"\bfront\s+page\s+for\b",
    )
]


def title_gate(*titles):
    """标题收录判定：返回 (通过, 原因)。标题透露出要下载安装的不要。"""
    for t in titles:
        if not t:
            continue
        low = t.lower()
        # “guessing game”（如“Daily word-guessing game”）：猜词/猜动物类
        # 纯游戏，按游戏口径一律拦；“in your browser”豁免不适用——游戏
        # 也在浏览器里跑（2026-12-04 11:07 CST 轮：Middle Word Hub 已进
        # 热点榜；离线验过全库 7107 条，只多拦 Middle Word Hub 与
        # Mystery Beast（Reddit 站内游戏帖）2 条，0 误伤）。2026-12-12
        # 15:07 CST 轮 Herdict（“crowd-guessing slider game”，guessing
        # 与 game 之间隔了一个词）漏进热点榜，放宽为中间最多隔两个词；
        # 离线验过全库 9277 条，命中仍只有 Middle Word Hub、Mystery
        # Beast、Herdict 3 条纯游戏，0 误伤
        if re.search(r"\bguessing\b(?:\s+\w+){0,2}\s+game\b", low):
            return False, "game_title"
        # “geography game”（如“a daily geography game where the rarest
        # answer wins”）：每日地理竞猜类纯游戏，按游戏口径一律拦
        # （2026-12-10 00:07 CST 轮：Rarest Place 已进热点榜；离线验过
        # 全库 8699 条，只多拦这一条，0 误伤）
        if re.search(r"\bgeography\s+game\b", low):
            return False, "game_title"
        # “landing game”（如“Free 747 landing game”）：飞机着陆类
        # 纯游戏，按游戏口径一律拦（2026-12-23 23:07 CST 轮：
        # 27 LEFT 已进热点榜；离线验过全库 9109 条，只命中本条，0 误伤）
        if re.search(r"\blanding\s+game\b", low):
            return False, "game_title"
        # “tower defense”：塔防类纯游戏，按游戏口径一律拦
        # （2026-12-26 08:37 CST 轮：Dex Defense 已进热点榜；
        # 离线验过全库 8835 条，标题/简介命中 2 条——Dex Defense
        # 与 Torii Defense，均为纯塔防游戏，0 误伤）
        if re.search(r"\btower\s+defense\b", low):
            return False, "game_title"
        # “minesweeper”：扫雷类纯游戏，按游戏口径一律拦
        # （2026-12-26 15:07 CST 轮：Minesweeper on a Torus
        # 已进热点榜；离线验过全库标题/简介命中 2 条——本条与
        # App Store 扫雷应用，均为纯游戏，0 误伤）
        if re.search(r"\bminesweeper\b", low):
            return False, "game_title"
        # “browser game”：浏览器纯游戏自述，按游戏口径一律拦
        # （2026-12-26 16:07 CST 轮：Xerras 已进热点榜；离线验过
        # 全库标题/简介命中 14 条，均为纯游戏，0 误伤）
        if re.search(r"\bbrowser\s+game\b", low):
            return False, "game_title"
        # “browser stealth”（如“3D browser stealth puzzle”）：
        # 浏览器潜行类纯游戏，按游戏口径一律拦
        # （2026-12-26 18:07 CST 轮：Time Echo 已进热点榜；
        # 离线验过全库标题/简介命中 2 条，均为纯游戏，0 误伤）
        if re.search(r"\bbrowser\s+stealth\b", low):
            return False, "game_title"
        # “dirt bike game”：越野摩托类纯游戏，按游戏口径一律拦
        # （2026-12-27 07:37 CST 轮：Hill Raisers 已进热点榜；
        # 离线验过全库标题/简介只命中本条，0 误伤）
        if re.search(r"\bdirt\s+bike\s+game\b", low):
            return False, "game_title"
        # “chase game”（如“Chase game on the live subways”）：
        # 追逐类纯游戏，按游戏口径一律拦（2026-12-24 00:07
        # CST 轮：Dosirun 新到；离线验过全库 9114 条，只命中
        # 本条，0 误伤）
        if re.search(r"\bchase\s+game\b", low):
            return False, "game_title"
        # “horror game”（如“Last Plug – An extension cord horror
        # game”）：恐怖类纯游戏（2026-12-29 23:37 CST 轮新到；
        # 离线验过全库只命中本条，0 误伤）
        if re.search(r"\bhorror\s+game\b", low):
            return False, "game_title"
        # “daily game”（如“Calibrated – a daily game with no words or
        # trivia, just your senses”）：每日游戏类纯游戏，按游戏口径一
        # 律拦（2026-12-11 03:07 CST 轮：Calibrated 已进热点榜；
        # 离线验过全库 8953 条，标题含此写法共 5 条——Calibrated、
        # Cooked Yet（猜真图还是 AI 图）、Geography Daily Game
        # Revisited（HN 站内帖）、enduser.fun（LLM 猜答案游戏）、
        # Daily Game Online（游戏站），全是纯游戏，0 误伤）
        # 2026-12-15 11:07 CST 轮放宽为 daily (browser) game(s)：
        # NewGameDrops（“daily browser games with same-day answer
        # pages”，每日游戏加同日答案页）漏进热点榜；离线验过全库
        # 9940 条，命中 8 条全是每日纯游戏站，0 误伤
        if re.search(r"\bdaily\s+(?:browser\s+)?games?\b", low):
            return False, "game_title"
        # “arcade … game”（如“A 90s 16-Bit Arcade Hockey Game”）：
        # 街机类纯游戏，按游戏口径一律拦（2027-01-02 05:07 CST
        # 轮已进热点榜；离线验过全库 8596 条标题，命中 6 条全是
        # 街机纯游戏，0 误伤）
        if re.search(r"\barcade\b(?:\s+\w+){0,2}\s+game\b", low):
            return False, "game_title"
        # “daily trivia”（如“Deep Cut - Daily trivia where popular
        # answers make you lose”）：每日答题类纯游戏，按游戏口径一律
        # 拦（2026-12-18 02:37 CST 轮：Deep Cut 已进热点榜；离线验过
        # 全库 8658 条，命中 3 条全是每日答题纯游戏，0 误伤）
        # 2026-12-20 05:37 CST 轮放宽为 daily 后 25 字内出现 trivia：
        # GeoFC（“Daily map-based trivia for 42 football clubs”）
        # 漏进热点榜第 2 条；离线验过全库 8682 条，命中 7 条全是
        # 每日答题纯游戏，0 误伤
        if re.search(r"\bdaily\b.{0,25}\btrivia\b", low):
            return False, "game_title"
        # “daily quiz”（如“Octet – a daily quiz where each of the
        # eight rounds works differently”）：每日答题类纯游戏，按游戏
        # 口径一律拦（2026-12-19 11:07 CST 轮：Octet 已进热点榜；
        # 离线验过全库 8658 条，命中 3 条全是每日答题纯游戏，0 误伤）
        if re.search(r"\bdaily\s+quiz\b", low):
            return False, "game_title"
        # “trivia game”（如“Trivian – a fun trivia game to play with
        # the family”）：答题类纯游戏，按游戏口径一律拦；须在豁免之前
        # 拦（2026-12-23 04:07 PST 轮：Trivian 进当日归档；离线验过
        # 全库 9100 条，命中 4 条全是答题纯游戏，0 误伤）
        if re.search(r"\btrivia\s+game\b", low):
            return False, "game_title"
        # “-style game”（如“SimCity-style game on real OpenStreetMap
        # cities”“Wordle-style game”“GTA-style game”）：以某游戏为
        # 模板的纯游戏自述，按游戏口径一律拦；须在豁免之前拦
        # （2026-12-13 07:37 CST 轮：SimAnyCity 已进热点榜第 10 条；
        # 离线验过全库 9483 条，命中 3 条全是纯游戏，0 误伤）
        if re.search(r"\b\w+-style\s+game\b", low):
            return False, "game_title"
        # "clicker game(s)"（如"Free idle clicker games you can play in
        # your browser"）：放置点击类纯游戏站，按游戏口径一律拦；与
        # "guessing game"规则同理，须在豁免之前拦（2026-12-07 20:07 CST
        # 轮：ClickerGamesHub 已进热点榜第 2 条；离线验过全库 7901 条，
        # 标题含此写法 0 条——ClickerGamesHub 标题无空格写成一个词，
        # 标题门够不着，靠简介门与精确链接封禁兜底）
        if re.search(r"\bclicker\s+games?\b", low):
            return False, "game_title"
        # “shooter”（如“a 1996 Mac shooter rebuilt from its 68k code”、
        # “a browser maze shooter”、“a tank shooter”）：射击类纯游戏，
        # 按游戏口径一律拦；须在豁免之前拦（2026-12-07 21:37 CST 轮：
        # Foobar vs. the DEA 已进热点榜；离线验过全库 7915 条，标题含
        # shooter 共 5 条，全是纯游戏——AGI: Robots Awake、 BongBong、
        # Bubble Shooter、Qake、Foobar，0 误伤）
        if re.search(r"\bshooter\b", low):
            return False, "game_title"
        # “open-world game”（如“Any US town as a story-driven open-world
        # game”）：开放世界类纯游戏，按游戏口径一律拦；须在豁免之前拦
        # （2026-12-08 02:37 CST 轮：GameMog 已进热点榜；离线验过全库
        # 7998 条，只多拦 GameMog 这一条，0 误伤）
        if re.search(r"\bopen-world\s+game\b", low):
            return False, "game_title"
        # “directory of …”（如“TechGenerous – A directory of 68
        # genuinely free AI tool alternatives”、“A chronological
        # directory of history podcasts”）：标题自称目录站，只链向
        # 别的工具/内容、本身不提供任何能直接用的工具，按“不收目录
        # 页”拦；须在豁免之前拦（2026-12-10 02:07 CST 轮先加
        # “a directory of”，2026-12-15 02:37 CST 轮放宽为
        # “directory of”：离线验过全库 9823 条，命中 6 条全是目录
        # 站，0 误伤）
        if re.search(r"\bdirectory\s+of\b", low):
            return False, "directory_title"
        # “launch directory”（如“LaunchMori – a product launch
        # directory you can query over MCP”）：产品发布目录站，只
        # 链向别的产品、本身不提供能直接用的工具，按“不收目录
        # 页”拦；须在豁免之前拦（2026-12-14 22:37 CST 轮：
        # LaunchMori 已进热点榜，browser.open 实测为 1327 个产品
        # 的目录；离线验过全库 9773 条，仅命中本条，0 误伤）
        if re.search(r"\blaunch\s+directory\b", low):
            return False, "directory_title"
        # “blind test”（如“Blind test of 12 AI image models, ranked
        # with MaxDiff”）：盲测问卷/投票调查，收集用户偏好投票的研究页，
        # 不是能直接用的工具，按“不收问卷测评”拦；须在豁免之前拦
        # （2026-12-10 02:07 CST 轮：Image Battle 已进当日归档；离线验
        # 过全库 8723 条，只多拦这一条，0 误伤）
        if re.search(r"\bblind\s+test\b", low):
            return False, "survey_title"
        # “benchmarking”（如“Benchmarking VLMs, APIs, Pipelines
        # against small OCR models”）：基准评测报告/框架自述，
        # 页面是结果查看或须安装的框架、没有点开能直接用的工具，
        # 按基准报告页拦；须在豁免之前拦（2026-12-28 06:07 CST
        # 轮：OCR engine evaluation 已进热点榜；离线验过全库
        # 8804 条，标题含此词共 7 条，全是仓库/文章/游戏/报告，
        # 0 误伤）
        if re.search(r"\bbenchmarking\b", low):
            return False, "article_title"
        # “git hook”（如“Local Git hook for active code review”）：
        # 装进本地仓库运行的提交钩子，须下载安装、不是点开就能用
        # 的浏览器工具，按需安装的本地工具拦；须在豁免之前拦
        # （2026-12-13 11:37 CST 轮：kanko 已进热点榜第 3 条；
        # 离线验过全库 9490 条，命中 2 条全是本地 Git hook，
        # 0 误伤）
        if re.search(r"\bgit\s+hooks?\b", low):
            return False, "installable_title"
        # “scrolling explainer”（如“Understanding Agile – a scrolling
        # explainer built around one loop”）：滚动讲解阅读页，主体是
        # 分章节讲概念的长文、没有能直接用的工具，按文章页拦；须在
        # 豁免之前拦（2026-12-14 03:07 CST 轮：Understanding Agile
        # 已进热点榜第 2 条；离线验过全库 9587 条，仅命中本条，
        # 0 误伤；“interactive explainer”类可交互工具不在此列）
        if re.search(r"\bscrolling\s+explainer\b", low):
            return False, "article_title"
        # "RTS"（如 "a base-building RTS in plain JavaScript"）：
        # 即时战略游戏的类型自述，网页工具标题里不会出现；须在
        # 豁免之前拦（2026-12-14 20:07 CST 轮：Stormcrown 纯游戏
        # 混入热点榜第 4 名；离线验过全库 9739 条，标题含 RTS 共
        # 3 条全是纯游戏，0 误伤；链接门同步封 stormcrown.in）
        if re.search(r"\brts\b", low):
            return False, "game_title"
        # “debugging game”/“cozy game”（如“Spot the Bug, a Free
        # Debugging Game”“A cozy game where you write books by
        # finding rare words”）：纯游戏类型自述，按游戏口径一律
        # 拦；须在豁免之前拦（2026-12-20 23:37 CST 轮：Diffective
        # 与 Spellion 两条纯游戏混入热点榜；离线验过全库，两条
        # 写法各仅命中本条，0 误伤）
        if re.search(r"\b(?:debugging|cozy)\s+game\b", low):
            return False, "game_title"
        # “party game”/“multiplayer … game”/“matching game”（如
        # “We built a multiplayer party game”、“Oil-paint color
        # matching game”）：纯游戏类型自述，按游戏口径一律拦；须在
        # 豁免之前拦（2026-12-21 23:37 CST 轮：Winter Post 与
        # Color Mixing 两条纯游戏混入热点榜；离线验过全库 8846
        # 条，三种写法命中 5+2 条全是纯游戏，0 误伤）
        # "cleaning game" / "status bar"（2026-12-30 18:07 CST 轮：
        # Robotchichi 纯游戏与 Pawbar 桌面状态栏混入；离线验全库
        # 9002 条，两种写法各仅命中本条，0 误伤）
        if re.search(r"\bcleaning\s+game\b", low):
            return False, "game_title"
        if re.search(r"\bstatus\s+bar\b", low):
            return False, "installable_title"
        if re.search(r"\bparty\s+game\b", low) or re.search(
                r"\bmultiplayer\b.{0,30}\bgame\b", low) or re.search(
                r"\bmatching\s+game\b", low):
            return False, "game_title"
        # “Linux server”（如“Olivares AI, a Linux server for all the
        # AI and local models”）：装在自己服务器上跑的自托管软件，
        # 不是点开就能用的浏览器工具，按需安装拦；须在豁免之前拦
        # （2026-12-21 23:37 CST 轮：Olivares AI 混入热点榜，实测
        # 页上有 download/install 信号；离线验过全库 8846 条，仅
        # 命中本条，0 误伤）
        if re.search(r"\blinux\s+server\b", low):
            return False, "installable_title"
        if any(e in low for e in _TITLE_EXEMPT):
            continue
        # “离线 + 本地”同时出现 = 在本机上跑的工具（如本地大模型桌面应用）；
        # 单独的“离线”不拦——有的网页工具本身就是离线可用的（如钢琴学习站）
        if "offline" in low and "local" in low:
            return False, "installable_title"
        if "离线" in t and "本地" in t:
            return False, "installable_title"
        if "remote desktop" in low or "desktop wallpaper" in low:
            # “远程桌面/桌面壁纸”是特例：remote desktop 有网页版，
            # desktop wallpaper 生成器本身就是在线工具
            continue
        # “你……客户端”句式（如“你的浏览器/SSH 客户端用上后量子密钥交换
        # 了吗？”）：这里的“客户端”是被检查的对象、不是要下载的软件，
        # 不应命中“客户端”规则；先去掉再匹配（2026-12-04 19:11 晚报：
        # Am I Post-Quantum 误拦；离线验过全库 7261 条只放行这一条，
        # Parcel 等真桌面客户端照常拦，0 误伤）
        tc = t.replace("客户端", "") if re.search(r"你.{0,12}客户端", t) else t
        for rx in _TITLE_BLOCK_RES:
            if rx.search(tc):
                return False, "installable_title"
    return True, ""


# 信源简介里的“要下载安装”信号（2026-11-25 09:25 PST 轮：Ileta 泄漏——
# 标题只有“Ileta”不露痕迹，简介却明写“Draw and simulate … circuits on
# Android”“Free to download”，标题门与首页实测都够不着——简介是信源自己
# 写的产品描述，首页是开发商通用落地页（lyrasoftlab.com），两者都没把
# “Android 应用”写进标题/首页正文；Ileta 已被 Bing 收录，英文详情页
# 在线返回 200。只拦表意明确的，简介里明确写工具本身在浏览器/网页里用
# 的（web app / browser app / available in the browser 等——“in the browser”
# 只认“工具本身在浏览器里用”的写法，Clary 的“record once in the browser”
# 只是录音的一次性步骤、产品本身是 iPhone 应用，不算豁免；见 summary_gate）
# 1469 条过门条目：新拦 24 条，逐条核过全是真泄漏（Ileta、Yuktisa Fit、
# StoryPass、Wake、DubTab、PureSound、Outloud Reader、Sikemux、Wavefunction、
# Rchive、Passdroid、Smartesto、Hammerspoon、ArkWarden、NotchMuse、Expose AI、
# Blobby、MigraMemo、inlabel、AiryNight、LightScroll、Clary、Locus、
# Quickcapture），0 误伤；以下写法特意没收：“App Store/Google Play”（TapCraft
# 的“App Store screenshots”是产出物、Play Console Store 的 Google Play 是
# 发布对象——其简介里的“Android app”指客户要发布的 app，本身是服务市场，
# 故“marketplace”也在豁免里）；“on Android/iOS”只拦不带“works inside”
# （AstraEye 的“works inside ChatGPT and Claude, and on Android”指宿主应用）；
# 含“and web”的（如 Hailbell“for iOS, Android and web”）说明有网页端，不拦。
_SUMMARY_EXEMPT = ("no install", "no download", "no installation",
                    "runs in your browser", "in your browser",
                    "works in the browser", "and in the browser",
                    "available in the browser", "directly in the browser",
                    "entirely in the browser", "right in the browser",
                    "use it in the browser",
                    "web-based", "browser-based", "web app", "browser app",
                    "joins from a link", "not a native", "and web",
                    "works inside", "marketplace",
                    # “without installing …”（如 LinkToText“without installing
                    # a browser extension”）与“available as a website”（如
                    # Flipshope“available as a website, a Chrome extension,
                    # and Android and iPhone apps”）都说明有网页端可用，
                    # 扩展只是伴生品，不拦（2026-12-09 22:37 CST 轮）
                    "without installing", "available as a website",
                    "免安装", "无需安装", "不用安装", "无需下载", "不用下载")
_SUMMARY_BLOCK_RES = [
    re.compile(p, re.IGNORECASE) for p in (
        r"\bfree\s+to\s+download\b",
        r"\bdownload\s+(the\s+)?app\b",
        r"\bdownload\s+(for|on)\s+(mac|macos|windows|ios|android|linux|iphone|ipad)\b",
        r"\bmac\s+app\s+store\b",
        r"\b(android|ios|iphone|ipad|macos)\s+(app|application)\b",
        r"\b(desktop|mobile)\s+(app|application|version|edition|client)\b",
        r"\bfor\s+(android|ios|iphone|ipad)\b",
        r"\brequires?\s+(macos|windows\s+10|windows\s+11|ios|android)\b",
        r"\bon\s+your\s+(mac|windows|iphone|ipad|android)\b",
        r"\bon\s+(android|ios)\b",
        # 浏览器扩展味简介（2026-12-09 22:37 CST 轮：AI Punch 简介全文
        # 写“free Chrome extension”，标题与短简介都不露痕迹，实测也
        # 没拦住，进了热点榜；此前只 title_gate 认“Chrome extension”，
        # 简介门没有对应规则）。只认“产品本身就是扩展”的写法，避免
        # 误拦只把扩展当伴生品或分析对象的真工具站（如 ExtensionSafe
        # “a browser extension is safe to install”、Flipshope
        # “available as a website, a Chrome extension …”、
        # LinkToText“without installing a browser extension”——
        # 后两类已由上方豁免保住）；离线验过全库 8667 条，新拦 20 条
        # （AI Punch、ReelsBlocker、TransposeAny 等 19 个真扩展 +
        # 1 篇 Dev.to 文章，本就被别的门拦），0 误伤。
        r"\bis\s+an?\s+(free\s+)?(google\s+)?(chrome|firefox|edge|safari|browser|vscode)\s+extensions?(?![\w'])",
        r"\b(free\s+)?(google\s+)?(chrome|firefox|edge|safari|browser|vscode)\s+extensions?(?![\w'])\s+(for|that|which)\b",
        r"\binstall(ing)?\s+(a\s+)?(the\s+)?(free\s+)?(google\s+)?(chrome|firefox|edge|safari|browser|vscode)\s+extensions?(?![\w'])",
        # “A browser extension and prompt library”写法（2026-12-15
        # 00:37 CST 轮：FlashPrompt 简介如此自述，产品本身是扩展、
        # 输出显示在扩展面板里，上面三条规则都够不着，进了热点
        # 榜）；离线验过全库 9791 条，只命中本条，0 误伤
        r"\b(chrome|firefox|edge|safari|browser|vscode)\s+extensions?\s+and\b",
        # Claude Code 插件味简介（2026-12-14 08:37 CST 轮：Compiled
        # 简介全文写“It's a plugin that you can add in Claude Code”，
        # 标题不露痕迹、实测信号 plugin_install 只认 install 在前
        # 的写法，进了热点榜）。只认“plugin … add/install”与
        # “/plugin marketplace add|install”命令写法；离线验过全库
        # 9601 条，只命中本条与 3 条本已被拦的 Claude Code 插件
        # 条目，0 误伤在榜条目
        r"\bplugin\b[^.]{0,40}\b(add|install)\b",
        r"/plugin\s+(marketplace\s+add|install)\b",
    )
]


# 注：简介门未收“self-hosted / self-hostable”规则（2026-12-02 21:37 CST
# 轮离线验过 2662 条过门条目：新拦 5 条，其中 Spendgap.ai 是误伤——
# 其简介只是说“也想发布一个 self-hosted 版本”，产品本身是免费的
# 在线发票收集工具；故只靠域名门封 withvibe.dev 这类整站自托管产品，
# 不把 self-hosted 写进简介门，避免误拦带自托管选项的在线工具）
def summary_gate(*texts):
    """简介收录判定：返回 (通过, 原因)。简介透露出要下载安装的不要。

    豁免与信号都在简介全文上判定（各字段合并后），避免信号与豁免分处
    summary / summary_full 两个字段时误拦（如 Ribbon Architect 的“iOS
    app”与“in the browser”分处两处）。
    """
    text = " ".join(t for t in texts if t)
    if not text:
        return True, ""
    low = text.lower()
    # "clicker game(s)"（如"Play free clicker games in your browser"）：
    # 放置点击类纯游戏站，按游戏口径一律拦；简介门豁免"in your browser"
    # 会先放行（游戏也在浏览器里跑），故须在豁免之前拦（2026-12-07
    # 20:07 CST 轮：ClickerGamesHub 已进热点榜第 2 条；离线验过全库
    # 7901 条，只多拦 Joyzup 与 ClickerGamesHub 2 条，0 误伤——
    # Netclicker 等真工具不含"clicker game"写法）
    if re.search(r"\bclicker\s+games?\b", low):
        return False, "game_summary"
    if any(e in low for e in _SUMMARY_EXEMPT):
        return True, ""
    for rx in _SUMMARY_BLOCK_RES:
        if rx.search(text):
            return False, "installable_summary"
    return True, ""


# ---------------------------------------------------------------- 进榜前实测（方案 B）
# 2026-11-17 用户选定方案 B：新条目进热点榜前，先实测一次链接网站本身。
# 背景：目录（Ignlab、ListBulb）描述与实站不符的泄漏（Matikiri 自称 AI
# 音乐工具、实为印尼语 K-Pop 流媒体站；Codecaine 标题不提 Mac、却是 macOS
# 桌面应用；CodeGraphy 只 local 安装；Vindle 需 TestFlight）靠域名黑名单
# 与标题门看不出来，此前全靠每轮人工浏览器抽查才拦得住。
# 实测是 HTTP 拉取 + 内容信号，不是浏览器渲染：能拦住“要下载安装”类
# （下载按钮、安装包、pip/npm/npx、docker、git clone、应用商店、扩展、
# macOS/Apple Silicon 平台表述等在首页正文里露痕迹的），拦不住纯语义
# 不符类（流媒体站、目录站、规范文档站、纯 API 落地页等——首页正文里
# 没有安装信号，需人工抽查）与 JS 空壳页（正文几乎无字）。
# 信号调优：离线以 165 条在榜好工具 + 82 条已知泄漏为基准测得
# （好集误拦 10 条、坏集拦住 47 条、另 4 条因 403 暂不上榜）；
# 紧豁免（页上明确说工具本身在浏览器里用）只救好页、不放坏页；
# waitlist / self_hosted 已去掉（误伤多、独特拦截为 0）。
# 适用范围：所有信源的新到条目（泄漏同样来自 HN Show、Reddit、Product
# Hunt，不只目录站；每轮新到过机械门约 3 条，覆盖全部只多几次检查）。
# 结果按规范化链接缓存进 data/verify_cache.json（本机文件，不推送）：
# pass 只验一次；fail 记原因、7 天后复验；unknown（403/429/5xx/超时/
# 网络错/机器人验证页）本轮不上榜、下轮重试，最多 3 次后每天复验一次，
# 永不因网络抖动把好工具永久封掉。功能上线前已入库的老条目不追溯。
# 人工复核：删掉 data/verify_cache.json 里某条记录即可让它下轮重验
# （但信号是确定性的，重验仍会拦）；误拦的好工具由人工在浏览器里核实后，
# 把该条目的 status 改成 "pass"（reason 记 manual），之后不再复验、照常上榜。
PROBE_TIMEOUT = 10
PROBE_MAX_BYTES = 1024 * 1024
PROBE_WORKERS = 8
PROBE_MAX_PER_ROUND = 40
PROBE_MAX_UNKNOWN_ATTEMPTS = 3
PROBE_UNKNOWN_RETRY_HOURS = 24
PROBE_FAIL_RETRY_DAYS = 7
PROBE_VERIFY_WINDOW_DAYS = 7

# 首页正文里的“要下载安装”信号（只拦表意明确的安装动作，不拦“下载结果”
# 之类的输出动作——例如“Download PDF/CSV/PNG”是导出文件，不是装应用）。
PROBE_SIGNALS = [
    ("download_platform",
     r"download\s+(for|on)\s+(mac|macos|windows|ios|android|linux|iphone|ipad)\b"),
    ("download_app", r"download\s+(the\s+)?app\b"),
    # "Agent App Store"（代理应用商店导航）不是苹果 App Store，用否定回顾
    # 排除；开头的 \b 不能丢，否则会命中 "WhatsApp Store"。
    ("app_store", r"(?<!agent\s)\bapp\s+store\b"),
    ("google_play", r"\bgoogle\s+play\b"),
    ("testflight", r"\btestflight\b"),
    # 2026-11-24 离线调优新增（应用分发 CTA 类软信号，见
    # _PROBE_EXEMPTABLE_SIGNALS）：ohhai（“Get the app / Get Ohhai for
    # Mac”）、outloudreader（“Get the app / Free to download · iOS &
    # Android”）等应用营销页只用这类 CTA、不用“App Store / Google Play”
    # 字样，旧信号够不着；离线验证：119 条已发布条目实测 0 误伤，
    # 坏集 20 条里命中 3 条（ohhai 命中 get_the_app 与
    # get_app_for_platform，outloudreader 命中 get_the_app 与
    # free_to_download）；与 app_store 同类处理——真网页工具页脚的
    # “也有手机版”提及靠 browser-use 豁免放行。get_app_for_platform
    # 的产品词用 (?-i:[A-Z]...) 要求首字母真实大写，避免“Get started
    # for Mac”这类小写文案误伤；“Download <产品名>”（astor.app 的
    # “Download Astor”）与“Get <产品名>”（tendor.md 的“Get Tendor”）
    # 实测误伤太多（41/115、74/115），仍拦不住，靠人工抽查兜底。
    ("get_the_app", r"\bget\s+the\s+app\b"),
    ("get_app_for_platform",
     r"\bget\s+(?-i:[A-Z][a-z]{2,})\s+for\s+(mac|windows|ios|iphone|android)\b"),
    ("free_to_download", r"\bfree\s+to\s+download\b"),
    # 多语言下载包：韩文 다운로드 / 中文 下载 + 安装包后缀
    ("download_pkg",
     r"(download|다운로드|下载)\b[^\n]{0,80}\.(dmg|exe|apk|msi|pkg)\b"),
    ("pip_install", r"\bpip\s+install\b"),
    # 2026-11-25 05:07 PST 轮补：Enano 首页用 pipx install 安装本地 CLI，
    # pipx 是 pip_install 之外的包管理器安装写法，之前信号表里漏了，补上
    ("pipx_install", r"\bpipx\s+install\b"),
    # 2026-11-29 16:37 CST 轮补：Aksh 官网用 flatpak install 安装 Linux
    # 桌面应用，信号表里只有 pipx/brew/cargo 等包管理器写法，漏了
    # flatpak；与 brew_install 同类精确写法
    ("flatpak_install", r"\bflatpak\s+install\b"),
    ("npm_install", r"\bnpm\s+(install|i)\s+\S"),
    ("npx_run", r"\bnpx\s+\S"),
    ("pnpm_add", r"\bpnpm\s+(add|install)\b"),
    ("yarn_add", r"\byarn\s+(add|install)\b"),
    ("brew_install", r"\bbrew\s+install\b"),
    ("cargo_install", r"\bcargo\s+install\b"),
    ("go_install", r"\bgo\s+install\b"),
    # 2026-12-05 19:37 CST 轮补：Laravel-go-tenancy 文档页明写
    # `go get github.com/martinshaw/laravel-go-tenancy@latest`，是 Go
    # 模块安装命令，旧信号表只有 go install、够不着 go get，探查误判
    # pass、混入热点榜；补 go_get 与 go_install 同类硬信号。写法要求
    # go get 后紧跟含 / 或 @ 的词（模块路径或 @版本），不认 “go get
    # started” 这类普通英文，避免误伤；离线验过全库标题/简介 0 误伤
    ("go_get", r"\bgo\s+get\s+\S*[@/]\S*"),
    ("gem_install", r"\bgem\s+install\b"),
    ("docker_run", r"\bdocker\s+(run|compose|pull)\b"),
    ("git_clone", r"\bgit\s+clone\b"),
    ("curl_pipe_sh", r"\bcurl\b[^|\n]{0,120}\|\s*(sh|bash)\b"),
    ("wget_pipe_sh", r"\bwget\b[^|\n]{0,120}\|\s*(sh|bash)\b"),
    ("add_to_chrome", r"\badd\s+to\s+chrome\b"),
    ("extension_install",
     r"(install|add|get)\s+(the\s+)?(chrome|firefox|browser|edge|safari)\s+extension\b"),
    # 2026-11-19 09:37 CST 轮补：ngTestFoundry 首页明写 "is a VS Code
    # extension"（Install from Marketplace），是须下载安装的编辑器扩展，
    # 旧信号（extension_install 只认浏览器扩展）够不着这种写法
    ("vscode_extension", r"\bvs\s*code\s+extension\b"),
    ("mac_app", r"\b(mac|macos)\s+app\b"),
    ("windows_app", r"\bwindows\s+app\b"),
    ("requires_platform",
     r"\brequires?\s+(macos|windows\s+10|windows\s+11|ios|android)\b"),
    ("hypervisor", r"\bhypervisor\b"),
    ("iso_download", r"download\b[^\n]{0,80}\.iso\b"),
    ("apk_download", r"download\b[^\n]{0,60}\.apk\b"),
    ("plugin_install", r"\binstall\b[^\n]{0,80}\bplugin\b"),
    # 2026-12-14 08:37 CST 轮补：Compiled 落地页写 Claude Code
    # 命令“/plugin marketplace add …”“/plugin install …”，plugin
    # 在 install 之前，旧 plugin_install 够不着，探查误判 pass；
    # 补命令式写法，与 plugin_install 同类硬信号
    ("claude_plugin_cmd", r"/plugin\s+(marketplace\s+add|install)\b"),
    ("cli_install", r"\binstall\b[^\n]{0,40}\bcli\b"),
    # 2026-11-17 补：AWS Emulator 漏网——页上写 "Install AWS Emulator
    # and start it on your laptop" 与 "runs as a native binary"，本地
    # 二进制需下载安装，旧信号（cli_install 等）够不着这两句。
    ("native_binary", r"\bnative\s+binary\b"),
    ("install_on_device",
     r"\binstall\b[^\n]{0,80}\bon\s+your\s+(laptop|computer|machine|device)\b"),
    # 桌面应用的平台表述（离线调优 R10 选定：好集 165 条误拦 10 条、
    # 坏集 82 条拦住 47 条、另 4 条因 403 暂不上榜；apple_silicon 排除
    # "Apple Silicon LLMs Guide" 之类指南标题，macbook 要求 40 字内出现
    # app，避免浏览器兼容列表误伤；waitlist / self_hosted 已去掉，
    # 误伤多、独特拦截为 0）
    ("apple_silicon", r"\bapple\s+silicon\b(?!\s+llm)"),
    ("macos_version", r"\bmacos\s+\d+(\.\d+)?\s+or\s+later\b"),
    ("macos_version_ko", r"\bmacos\s+\d+\s*이상\b"),
    ("notarized_apple", r"\bnotarized\s+by\s+apple\b"),
    ("macbook", r"\bmacbook\b[^.]{0,40}\bapp\b"),
    ("debian_iso", r"\bdebian\s+iso\b"),
    # 2026-12-02 23:37 CST 轮补：Cardgine 介绍页明写 “Coming soon to
    # Steam / Windows macOS Linux”，是即将上架 Steam 的桌面应用，
    # 旧信号够不着这种“即将上 Steam”的写法；只认 coming soon to
    # steam 这一精确表述，不认泛泛的 “on Steam”，避免误伤同时有
    # Steam 版的真网页工具；硬信号，不可豁免；全库标题/简介 0 命中
    ("steam_coming_soon", r"\bcoming\s+soon\s+to\s+steam\b"),
]
_PROBE_RES = [(name, re.compile(pat, re.IGNORECASE))
              for name, pat in PROBE_SIGNALS]

# 豁免只救“移动端伴生应用”类软信号（见 _PROBE_EXEMPTABLE_SIGNALS）：
# 页上明确说“工具本身就在浏览器里用”的强表述（动词紧贴
# in your browser / online），出现时取消软信号拦下——离线调优证明它
# 只救好页：历史 20 条豁免放行里，软信号 5 条均为真网页工具的页脚
# “也有手机版”提及。硬安装信号不豁免：2026-11-22 rmux（桌面应用，
# 页上 WASM 演示句触发豁免）与 2026-11-23 nlmexporter（Chrome 扩展
# 页，句 “runs in your browser” 触发豁免）都是被全页一票豁免放行的。
# 不用宽泛的 "in your browser"：扩展页也会说 "runs in your browser"。
PROBE_EXEMPT_PATTERNS = [
    r"\buse\s+(it\s+)?in\s+(your\s+)?browser\b",
    r"\btry\s+(it\s+)?in\s+(your\s+)?browser\b",
    r"\bstart\s+(free\s+)?in\s+your\s+browser\b",
    r"\bruns?\s+in\s+your\s+browser\b",
    r"\brunning\s+in\s+your\s+browser\b",
    r"\bworks?\s+in\s+your\s+browser\b",
    r"\bprocessed\s+in\s+your\s+browser\b",
    r"\buse\s+online\b",
    r"\btry\s+online\b",
    r"\bno\s+(download|install)\s+(needed|required)\b",
    r"\bruns\s+on\s+this\s+page\b",
]
_PROBE_EXEMPT_RES = [re.compile(p, re.IGNORECASE)
                     for p in PROBE_EXEMPT_PATTERNS]

# 豁免可覆盖的信号：仅移动端伴生应用类软信号。真网页工具页脚常写
# “Download on the App Store / Get it on Google Play”（也有手机版），
# 这类提及不代表工具本身须安装。下载包、包管理器安装、扩展安装、
# 桌面应用平台表述等硬信号不在此列——离线调优（2026-11-23，历史
# 20 条豁免放行全量）：软信号 5 条全为真工具，硬信号 15 条里含
# rmux、nlmexporter 两个已知漏网；现存 20 条均未在榜，改动不影响
# 任何在榜条目，只影响今后新到条目的实测（pass 结论不重验）。
# 2026-11-24 补入 get_the_app、get_app_for_platform、
# free_to_download（同类应用分发 CTA 软信号，离线验证 119 条已发布
# 条目 0 误伤）；注意：pass 结论不重验，收紧前已豁免放行的旧条目
# 仍带旧结论，须另做归档复查（2026-11-24 晨间复查即据此查出
# dc.flasktoken.com、pickode.com、tensorviz.dev、endlessle.com 四条
# 仍在榜的旧豁免漏网并封禁）。
_PROBE_EXEMPTABLE_SIGNALS = frozenset(
    ("app_store", "google_play", "testflight",
     "get_the_app", "get_app_for_platform", "free_to_download"))


def _visible_text(html_text):
    """去掉 script/style 标签后取可见文本（信号只在可见文本里找，
    不命中 <script> 里的 JSON 数据，避免误拦）。"""
    no_js = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html_text)
    no_tag = re.sub(r"(?is)<[^>]+>", " ", no_js)
    return re.sub(r"\s+", " ", html.unescape(no_tag)).strip()


def probe_site(url):
    """实测一个工具网站：返回 (状态, 原因, 详情)。
    状态：pass（像能直接用的网页工具）/ fail（确认不是）/
    unknown（这次没验出来：403/429/5xx/超时/网络错/机器人验证页）。
    只做一轮 HTTP 拉取，不渲染 JS、不点页面——SPA 空壳页也能过，
    靠“安装信号”拦，不靠“有没有交互元素”拦。"""
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as r:
            final_url = r.geturl()
            ctype = (r.headers.get("Content-Type") or "").lower()
            encoding = (r.headers.get("Content-Encoding") or "").lower()
            raw = r.read(PROBE_MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return "fail", "http_404", f"HTTP {e.code}"
        return "unknown", f"http_{e.code}", f"HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException) as e:
        return "unknown", "fetch_error", str(e)[:120]
    if len(raw) > PROBE_MAX_BYTES:
        raw = raw[:PROBE_MAX_BYTES]
    if encoding == "gzip":
        try:
            import gzip
            raw = gzip.decompress(raw)
        except Exception:
            return "unknown", "gzip_error", ""
    elif encoding and encoding != "identity":
        return "unknown", "unsupported_encoding", encoding[:40]
    # 跳转后的最终地址也要过收录门（防止链到应用商店/下载页）
    ok, why = tool_gate(final_url)
    if not ok:
        return "fail", "redirect_blocked", f"final URL blocked: {why} ({final_url[:120]})"
    if ctype and "html" not in ctype and "text" not in ctype:
        return "fail", "not_html", f"Content-Type: {ctype[:80]}"
    try:
        page = raw.decode("utf-8", errors="ignore")
    except Exception:
        return "unknown", "decode_error", ""
    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
    title = re.sub(r"\s+", " ", (m.group(1) if m else "")).strip().lower()
    if "404" in title or "page not found" in title:
        return "fail", "soft_404", f"title: {title[:80]}"
    text = _visible_text(page)
    low = text.lower()
    if ("verify you are human" in low or "checking your browser" in low
            or ("just a moment" in low and "cloudflare" in low)):
        return "unknown", "bot_check", "bot challenge page"
    if (len(text) < 600
            and re.search(r"(?i)<input[^>]*type=[\"']password[\"']", page)
            and ("log in" in low or "sign in" in low)):
        return "fail", "login_wall", "login-only page"
    exempt = any(rx.search(text) for rx in _PROBE_EXEMPT_RES)
    for name, rx in _PROBE_RES:
        for hit in rx.finditer(text):
            # "Coming soon App Store / Google Play" 只是页脚预告，
            # 不是已上架应用：跳过该次命中、继续找同信号的下一次命中
            if name in ("app_store", "google_play"):
                before = text[max(0, hit.start() - 25):hit.start()].lower()
                if "coming soon" in before:
                    continue
            if exempt and name in _PROBE_EXEMPTABLE_SIGNALS:
                return "pass", "exempt", f"browser-use claim overrides signal:{name}"
            snippet = text[max(0, hit.start() - 60):hit.end() + 60].strip()
            return "fail", f"signal:{name}", snippet[:200]
    return "pass", "", f"final: {final_url[:120]}"


def load_verify_cache(data_dir, now=None):
    """读 data/verify_cache.json；没有则新建（started_at 记功能上线时间，
    在此之前入库的老条目不追溯实测）。
    now 必须传本轮的 now：新建缓存时 started_at 取本轮 now，本轮新到
    条目（fetched_at == now）才能当轮成为候选；若取调用时刻的
    datetime.now()，会比 fetched_at 晚几秒，导致首轮永远 0 候选、
    缓存文件又因 0 候选不落盘，started_at 每轮后移、实测永不启动。"""
    path = os.path.join(data_dir, "verify_cache.json")
    if os.path.exists(path):
        try:
            cache = load_json(path)
            if isinstance(cache, dict) and isinstance(cache.get("items"), dict):
                return cache
        except (json.JSONDecodeError, AttributeError):
            pass
    started = now or datetime.now(timezone.utc)
    return {"version": 1,
            "started_at": started.isoformat(),
            "items": {}}


def run_verify_phase(history, kept_sources, cache, now, data_dir):
    """本轮实测：对新到、过机械门、未验过（或可重试）的条目并发拉取
    首页并判信号；结果写回缓存并原子落盘。返回统计 dict。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    try:
        started_dt = datetime.fromisoformat(cache.get("started_at", ""))
        if started_dt.tzinfo is None:
            started_dt = started_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        started_dt = now
    window = timedelta(days=PROBE_VERIFY_WINDOW_DAYS)
    cands = {}
    for it in history.values():
        if it.get("source_id") not in kept_sources:
            continue
        link = norm_link(it.get("resolved_link") or it.get("link", ""))
        if not link:
            continue
        ok, _ = tool_gate(link)
        if not ok:
            continue
        ok, _ = title_gate(it.get("title", ""), it.get("zh_title", ""))
        if not ok:
            continue
        ok, _ = summary_gate(it.get("summary", ""), it.get("summary_full", ""))
        if not ok:
            continue
        ent = cache["items"].get(link)
        try:
            fa = it.get("fetched_at", "")
            fdt = datetime.fromisoformat(fa) if fa else None
            if fdt is not None and fdt.tzinfo is None:
                fdt = fdt.replace(tzinfo=timezone.utc)
        except ValueError:
            fdt = None
        if ent is None:
            # 新条目才验：上线前入库的老条目不追溯。无记录条目不再设
            # 补验窗口过期：上榜门对这类条目 fail-closed（见下），若窗口
            # 过期又永不补验，条目会被永久挡在榜外
            if fdt is None or fdt < started_dt:
                continue
            cands[link] = fdt
            continue
        try:
            last = datetime.fromisoformat(ent.get("checked_at", ""))
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
        except ValueError:
            last = None
        st = ent.get("status")
        if st == "unknown":
            attempts = ent.get("attempts", 0)
            retry_after = (timedelta(minutes=30) if attempts < PROBE_MAX_UNKNOWN_ATTEMPTS
                           else timedelta(hours=PROBE_UNKNOWN_RETRY_HOURS))
            if last is None or (now - last) >= retry_after:
                cands[link] = fdt or now
        elif st == "fail":
            if last is None or (now - last) >= timedelta(days=PROBE_FAIL_RETRY_DAYS):
                cands[link] = fdt or now
    # 最旧优先：批量涌入超额时先验积压的旧条目，防止最新优先下超额
    # 条目轮轮被新条目挤掉、饿死在候选队列里
    ordered = sorted(cands.items(), key=lambda kv: kv[1])
    ordered = ordered[:PROBE_MAX_PER_ROUND]
    stats = {"probed": 0, "pass": 0, "fail": 0, "unknown": 0, "fails": []}
    if not ordered:
        # 0 候选也要落盘：否则新建缓存的 started_at 丢了，下轮重新
        # 建、started_at 后移，实测永远等不到候选
        save_json(os.path.join(data_dir, "verify_cache.json"), cache)
        return stats
    with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as ex:
        futs = {ex.submit(probe_site, link): link for link, _ in ordered}
        for fut in as_completed(futs):
            link = futs[fut]
            try:
                status, reason, detail = fut.result()
            except Exception as e:  # noqa: BLE001 - 单条实测异常不中断整轮
                status, reason, detail = "unknown", "probe_error", str(e)[:120]
            prev = cache["items"].get(link) or {}
            attempts = prev.get("attempts", 0) + 1 if prev.get("status") == "unknown" else 1
            cache["items"][link] = {
                "status": status, "reason": reason,
                "checked_at": now.isoformat(), "attempts": attempts,
                "detail": detail[:200],
            }
            stats["probed"] += 1
            stats[status] += 1
            if status == "fail":
                stats["fails"].append((link, reason))
    save_json(os.path.join(data_dir, "verify_cache.json"), cache)
    return stats


def resolve_url(url, timeout=15):
    """跟随跳转解析真实目标地址（HEAD 请求，不下载正文）。
    Product Hunt 的 /r/p/ 跳转链接用这个办法拿到工具官网；失败返回 None。"""
    try:
        req = urllib.request.Request(url, headers=UA, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.geturl()
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location") if e.headers else None
        if e.code in (301, 302, 303, 307, 308) and loc:
            nxt = urllib.parse.urljoin(url, loc)
            if nxt != url:
                return resolve_url(nxt, timeout=timeout)
        return None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException):
        return None


def resolve_smollaunch_page(url, timeout=10):
    """Smol Launch 产品页解析：RSS 只给目录站自己的 /products/<slug> 页，
    工具官网在页内 "Visit Website" 锚点上；失败返回 None（该条目跳过，
    不把目录页本身入库）。"""
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            page = r.read(500000).decode("utf-8", "ignore")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException):
        return None
    for m in re.finditer(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>',
                         page, re.I | re.S):
        text = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if text.lower() == "visit website":
            return html.unescape(m.group(1))
    return None


# ---------------------------------------------------------------- 抓取与解析

def fetch(url, timeout=25, attempts=2):
    last_err = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            last_err = e
            if i < attempts - 1:
                time.sleep(5)
    raise last_err


def parse_feed(body, source):
    """RSS 2.0 与 Atom 1.0 都解析，返回条目 dict 列表。"""
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return []
    items = []
    for el in root.iter():
        name = local_name(el.tag)
        if name not in ("item", "entry"):
            continue
        fields = {}
        for child in el:
            cn = local_name(child.tag)
            if cn in ("title", "link", "pubDate", "published", "updated",
                      "description", "summary", "content", "encoded"):
                if cn == "link":
                    href = child.get("href")
                    # Atom: <link href="..."/>；RSS: <link>url</link>
                    fields.setdefault("link", href or (child.text or "").strip())
                else:
                    fields.setdefault(cn, (child.text or "").strip())
        title = fields.get("title", "").strip()
        link = norm_link(fields.get("link", ""))
        if not title or not link:
            continue
        summary = strip_html(fields.get("description") or fields.get("summary") or "")
        if not summary:
            summary = strip_html(fields.get("content") or fields.get("encoded") or "")
        # 完整摘要：详情页用（卡片仍用 200 字短摘要）。只有比短摘要明显更长时
        # 才存，短摘要本身已完整的条目不存，省体积。收成完整的一段话，
        # 不截断到半句、不挂省略号（导读/正文摘要不允许截断）。
        summary_full = complete_para(summary, 1500) if len(summary) > 200 else ""
        # 工具站收录：Product Hunt 的 /r/p/ 跳转链接与 Reddit 的 [link]
        # 外链都藏在正文 HTML 里，先抠出来（跳转跟随在调用方做）。
        raw_html = (fields.get("content") or fields.get("encoded")
                    or fields.get("description") or "")
        redirect = ""
        ext_link = ""
        if source["id"] == "producthunt":
            m = re.search(r"https://www\.producthunt\.com/r/p/\d+[^\"'\s<>]*", raw_html)
            redirect = m.group(0) if m else ""
            if "Discussion | Link" in summary:
                summary = summary.split("Discussion | Link")[0].strip()
                summary_full = complete_para(summary, 1500) if len(summary) > 200 else ""
        elif source["id"].startswith("reddit-"):
            m = re.search(r'href="([^"]+)"[^>]*>\[link\]', raw_html)
            ext_link = m.group(1) if m else ""
        pub = parse_date(fields.get("pubDate") or fields.get("published")
                         or fields.get("updated"))
        item = {
            "title": title,
            "link": link,
            "source": source["name"],
            "source_id": source["id"],
            "published": pub,  # datetime 或 None（调用方补抓取时间）
            "summary": shorten(summary),
        }
        if redirect:
            item["_redirect"] = redirect
        if ext_link:
            item["_ext_link"] = ext_link
        if summary_full:
            item["summary_full"] = summary_full
        items.append(item)
    return items



# ---------------------------------------------------------------- Ignlab JSON 信源
# Ignlab Launch 公开 API（2026-11-16 实测，无需认证）：
#   GET https://launch.ignlab.net/api/v1/listings?limit=50&offset=0
# 返回 {"listings": [...], "categories": [...], "total": 7853,
#        "offset": 0, "limit": 50}，默认按 created_at 倒序（最新在前），
# limit/offset 分页可用；站方 FAQ 说明免费公开只读、有限流。
# 每条 listing：id / name / slug / url（工具官网）/ tagline /
# description / category / tags / pricing / upvotes /
# created_at（"2026-11-15 12:01:33"，UTC）/ listing_url。
# 每轮只取最新 50 条（约 8 小时量），不回填 7,853 条全库；去重与
# 收录门和 RSS 条目完全一样（按规范化链接判重、tool_gate + title_gate）。
IGNLAB_LIMIT = 50
IGNLAB_CATEGORY_MAP = {
    "Productivity": "productivity",
    "Developer Tools": "dev",
    "Design": "design",
    "Marketing": "productivity",
    "AI": "ai",
    "Analytics": "data",
    "Finance": "productivity",
    "No-Code": "dev",
    "Security": "dev",
    "Other": "productivity",
}


def parse_ignlab(body, source):
    """Ignlab /api/v1/listings 的 JSON，映射成与 parse_feed 相同的条目形状。"""
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    items = []
    for raw in (data.get("listings") or [])[:IGNLAB_LIMIT]:
        if not isinstance(raw, dict):
            continue
        name = (raw.get("name") or "").strip()
        link = norm_link(raw.get("url") or "")
        if not name or not link:
            continue
        tagline = (raw.get("tagline") or "").strip()
        desc = (raw.get("description") or "").strip()
        summary = shorten(tagline or desc)
        summary_full = complete_para(desc, 1500) if len(desc) > 200 else ""
        pub = parse_date(raw.get("created_at") or "")
        item = {
            "title": name,
            "link": link,
            "source": source["name"],
            "source_id": source["id"],
            "published": pub,
            "summary": summary,
            "_cat_hint": IGNLAB_CATEGORY_MAP.get(raw.get("category") or "",
                                                 "productivity"),
        }
        if summary_full:
            item["summary_full"] = summary_full
        items.append(item)
    return items


# ---------------------------------------------------------------- ListBulb JSON 信源
# ListBulb 公开 API（2026-11-16 实测，无需认证；站方 OpenAPI：
# https://www.listbulb.com/api/v1/openapi.json，说明“Read live catalog
# anonymously (no API key, at most 25 results per list call, rate
# limited per IP)”）：
#   GET https://www.listbulb.com/api/v1/recent?limit=25
# 返回 {"data": {"items": [...]}, "meta": {"apiVersion": "v1"}}；
# /recent 是“最近上线的工具”，每周日批量上新；前 3 条是 featured 置顶
# （2026-06/08 的旧条目，历史库 30 天淘汰会直接丢掉），其余按周次
# 分组，并非严格按 listedAt 倒序——但去重按规范化链接，旧条目不会
# 重复入库；每轮固定 25 条，稳态每周新增约 15-20 条。
# 每条 tool：slug / name / websiteUrl（工具官网）/ listbulbUrl /
# description / listingHeadline / logoUrl / imageUrl /
# category（{slug, name, liveToolCount}）/ tags / listedAt
# （ISO 8601，"2026-08-03T03:00:41.129Z"）/ featured / verification。
# 全站 live 工具共 541 条（/api/v1/tools 的 totalCount）。
# /api/v1/tools 支持 cursor 分页（limit 最大 25），暂不用；/recent
# 一轮 25 条已够用。每轮只取 /recent 一页，不回填全库；去重与收录门
# 和 RSS/Ignlab 条目完全一样（按规范化链接判重、tool_gate + title_gate）。
LISTBULB_LIMIT = 25
LISTBULB_CATEGORY_MAP = {
    "saas-marketing": "productivity",
    "dev-workflow": "dev",
    "small-accounts-mvps": "productivity",
    "ui-libraries": "design",
    "launch-websites": "productivity",
    "landing-page-waitlist": "design",
}


def parse_listbulb(body, source):
    """ListBulb /api/v1/recent 的 JSON，映射成与 parse_feed 相同的条目形状。"""
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    raw_items = (data.get("data") or {}).get("items") or []
    items = []
    for raw in raw_items[:LISTBULB_LIMIT]:
        if not isinstance(raw, dict):
            continue
        name = (raw.get("name") or "").strip()
        link = norm_link(raw.get("websiteUrl") or "")
        if not name or not link:
            continue
        headline = (raw.get("listingHeadline") or "").strip()
        desc = (raw.get("description") or "").strip()
        summary = shorten(headline or desc)
        summary_full = complete_para(desc, 1500) if len(desc) > 200 else ""
        pub = parse_date(raw.get("listedAt") or "")
        cat = raw.get("category") or {}
        cat_slug = cat.get("slug", "") if isinstance(cat, dict) else ""
        item = {
            "title": name,
            "link": link,
            "source": source["name"],
            "source_id": source["id"],
            "published": pub,
            "summary": summary,
            "_cat_hint": LISTBULB_CATEGORY_MAP.get(cat_slug, "productivity"),
        }
        if summary_full:
            item["summary_full"] = summary_full
        items.append(item)
    return items


# ---------------------------------------------------------------- MakerHunt JSON 信源
# MakerHunt 公开 API（2026-11-17 实测，无需认证）：
#   GET https://makerhunt.io/api/projects?sort=recent&limit=25
# 返回 {"success": true, "data": {"projects": [...], "pagination": {...}}}；
# sort=recent 按 created_at 倒序（默认 sort=upvotes 是全站热度榜，不是新品）；
# 每页 25 条，全站 1358 个项目，每轮只取第 1 页，不回填全库。
# 每条 project：id / name / slug / website_url（工具官网）/
# short_description / full_description（HTML）/ categories（列表）/
# created_at / launched_at / published_at / upvotes。
# 首批实测（2026-11-17）：25 条新品里机械门过 23 条，实测拦 7 条
# （移动应用/插件/SDK/纯 API），人工抽查又拦 5 条（广告平台、游戏 wiki、
# 等候名单、企业客服落地页、招聘版），可用 13 条。
MAKERHUNT_LIMIT = 25
MAKERHUNT_CATEGORY_MAP = {
    "Artificial Intelligence": "ai",
    "AI": "ai",
    "Developer Tools": "dev",
    "DevOps & Cloud": "dev",
    "APIs & Integrations": "dev",
    "Mobile Development": "dev",
    "Testing & QA": "dev",
    "Security": "dev",
    "Design Tools": "design",
    "UI/UX": "design",
    "Marketing Tools": "productivity",
    "SEO": "data",
    "Business Analytics": "data",
    "Finance & FinTech": "productivity",
    "E-commerce": "productivity",
    "Open Source": "opensource",
    "Gaming Tech": "productivity",
    "AR/VR": "productivity",
    "Robotics": "dev",
    "Prototyping": "design",
    "SaaS": "productivity",
    "Platforms": "productivity",
    "Productivity": "productivity",
}


def parse_makerhunt(body, source):
    """MakerHunt /api/projects?sort=recent 的 JSON，映射成 parse_feed 同款条目。"""
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    raw_items = (data.get("data") or {}).get("projects") or []
    items = []
    for raw in raw_items[:MAKERHUNT_LIMIT]:
        if not isinstance(raw, dict):
            continue
        name = (raw.get("name") or "").strip()
        link = norm_link(raw.get("website_url") or "")
        if not name or not link:
            continue
        short = (raw.get("short_description") or "").strip()
        full = strip_html(raw.get("full_description") or "")
        summary = shorten(short or full)
        summary_full = complete_para(full, 1500) if len(full) > 200 else ""
        pub = parse_date(raw.get("launched_at") or raw.get("published_at")
                         or raw.get("created_at") or "")
        cat_hint = "productivity"
        for c in (raw.get("categories") or []):
            if c in MAKERHUNT_CATEGORY_MAP:
                cat_hint = MAKERHUNT_CATEGORY_MAP[c]
                break
        item = {
            "title": name,
            "link": link,
            "source": source["name"],
            "source_id": source["id"],
            "published": pub,
            "summary": summary,
            "_cat_hint": cat_hint,
        }
        if summary_full:
            item["summary_full"] = summary_full
        items.append(item)
    return items


# ---------------------------------------------------------------- DevHunt JSON 信源
# DevHunt 公开 API（2026-11-17 实测，无需认证；/api/week-tools 本周
# 进行中返回 403，只取已完结周）：
#   GET https://devhunt.org/api/past-week-tools
# 返回最近 2 个已完结周的列表 [{week, startDate, endDate, products: [...]}]；
# 每周约 50-80 条新品（周一批量上新），只取接口返回的 2 周窗口，不回填全库。
# 每条 product：id / name / link（工具官网）/ description /
# devhunt_link（目录站内页）/ launch_date / votes_count。
# 首批实测（2026-11-17）：129 条里机械门过 107 条；开发工具目录含大量
# API/SDK/原生客户端/自托管，描述自述即非浏览器工具的已先行封域名，
# 其余走实测 + 每轮人工抽查。


def parse_devhunt(body, source):
    """DevHunt /api/past-week-tools 的 JSON，映射成 parse_feed 同款条目。"""
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    items = []
    for week in data:
        if not isinstance(week, dict):
            continue
        for raw in (week.get("products") or []):
            if not isinstance(raw, dict):
                continue
            name = (raw.get("name") or "").strip()
            link = norm_link(raw.get("link") or "")
            if not name or not link:
                continue
            # DevHunt API 偶尔返回占位条目（如 "New Item 27"，摘要为
            # "Some text" 填充），不是真实工具，直接跳过
            if re.match(r"^new item \d+$", name, re.I):
                continue
            desc = strip_html(raw.get("description") or "")
            summary = shorten(desc)
            summary_full = complete_para(desc, 1500) if len(desc) > 200 else ""
            pub = parse_date(raw.get("launch_date") or "")
            item = {
                "title": name,
                "link": link,
                "source": source["name"],
                "source_id": source["id"],
                "published": pub,
                "summary": summary,
                "_cat_hint": "dev",
            }
            if summary_full:
                item["summary_full"] = summary_full
            items.append(item)
    return items


JSON_PARSERS = {"ignlab": parse_ignlab, "listbulb": parse_listbulb,
                "makerhunt": parse_makerhunt, "devhunt": parse_devhunt}


# ---------------------------------------------------------------- 分类与打分

def classify(item, categories, fallback):
    text = (item["title"] + " " + item["summary"]).lower()
    for cat in categories:
        for kw in cat["keywords"]:
            if kw.lower() in text:
                return cat["key"]
    return fallback


def score(item, cfg, now):
    sc = cfg["scoring"]
    total = sc["base"]
    age_h = (now - item["_pub"]).total_seconds() / 3600.0
    for rule in sc["recency"]:
        if age_h <= rule["max_hours"]:
            total += rule["bonus"]
            break
    total += sc["tier_bonus"].get(item["_tier"], 0)
    text = (item["title"] + " " + item["summary"]).lower()
    dev_hits = sum(1 for kw in sc["dev_keywords"] if kw.lower() in text)
    total += min(dev_hits * sc["dev_keyword_bonus"], sc["dev_keyword_cap"])
    noise_hits = sum(1 for kw in sc["noise_keywords"] if kw.lower() in text)
    total += max(noise_hits * sc["noise_keyword_penalty"], sc["noise_keyword_floor"])
    return max(0, min(100, total))


# 主题关键词 -> 中文标签（推荐理由里只出现中文，不漏英文关键词）
REASON_LABELS = {
    "教程": "教程", "tutorial": "教程",
    "工具": "工具", "tool": "工具",
    "数据": "数据", "data": "数据",
    "案例": "案例", "case study": "案例",
    "开源": "开源", "open source": "开源",
    "指南": "指南", "guide": "指南",
    "复盘": "复盘", "postmortem": "复盘",
    "引擎": "引擎", "engine": "引擎",
    "优化": "优化", "optimization": "优化",
    "性能": "性能", "performance": "性能",
    "收入": "营收", "revenue": "营收",
    "销量": "销量", "sales": "销量",
    "经验": "经验教训", "教训": "经验教训", "lesson": "经验教训",
    "源码": "源码", "source code": "源码",
    "工作流": "工作流", "workflow": "工作流",
}


# 主题关键词 -> 英文标签（英文版推荐理由与标签用；键与 REASON_LABELS 完全一致）
REASON_LABELS_EN = {
    "AI": "AI", "人工智能": "AI",
    "免费": "Free", "free": "Free",
    "新工具": "New Tool",
    "发布": "Release", "launch": "Launch",
    "效率": "Productivity", "productivity": "Productivity",
    "设计": "Design", "design": "Design",
    "开发": "Development", "developer": "Development",
    "自动化": "Automation", "automation": "Automation",
    "助手": "Assistant", "assistant": "Assistant",
    "生成": "Generative", "生成式": "Generative",
    "教程": "Tutorial", "tutorial": "Tutorial",
    "工具": "Tools", "tool": "Tools",
    "数据": "Data", "data": "Data",
    "案例": "Case Study", "case study": "Case Study",
    "开源": "Open Source", "open source": "Open Source",
    "指南": "Guide", "guide": "Guide",
    "复盘": "Postmortem", "postmortem": "Postmortem",
    "引擎": "Engine", "engine": "Engine",
    "优化": "Optimization", "optimization": "Optimization",
    "性能": "Performance", "performance": "Performance",
    "收入": "Revenue", "revenue": "Revenue",
    "销量": "Sales", "sales": "Sales",
    "经验": "Lessons Learned", "教训": "Lessons Learned", "lesson": "Lessons Learned",
    "源码": "Source Code", "source code": "Source Code",
    "工作流": "Workflow", "workflow": "Workflow",
}


# 中文标签 -> 主题页 slug（B11/B16；与 REASON_LABELS 的值一一对应）
TAG_SLUGS = {
    "教程": "tutorial", "工具": "tools", "数据": "data", "案例": "case-study",
    "开源": "open-source", "指南": "guide", "复盘": "postmortem",
    "引擎": "engine", "优化": "optimization", "性能": "performance",
    "营收": "revenue", "销量": "sales", "经验教训": "lessons",
    "源码": "source-code", "工作流": "workflow",
}


# 中文标签 -> 英文标签；英文标签 -> 主题页 slug；两者并集供双语渲染共用
TAG_LABELS_EN = {}
for _kw, _cn in REASON_LABELS.items():
    TAG_LABELS_EN[_cn] = REASON_LABELS_EN[_kw]
# 补上 labels_for 能产出、但 REASON_LABELS 未覆盖的中文标签
# （dev_keywords 里的 AI/开发/设计/免费等）：否则英文存档报告的标签
# 回退成中文，且英文主题页会出现中文 slug 文件
for _kw, _en in REASON_LABELS_EN.items():
    TAG_LABELS_EN.setdefault(REASON_LABELS.get(_kw, _kw), _en)
TAG_SLUGS_EN = {TAG_LABELS_EN[cn]: slug for cn, slug in TAG_SLUGS.items()}
TAG_SLUGS_ALL = dict(TAG_SLUGS)
TAG_SLUGS_ALL.update(TAG_SLUGS_EN)


def labels_for(item, cfg):
    """标题+摘要命中主题关键词 -> 去重后的中文标签（B16/C1 共用）。"""
    text = (item["title"] + " " + (item.get("summary") or "")).lower()
    labels = []
    for kw in cfg["scoring"]["dev_keywords"]:
        if kw.lower() in text:
            lab = REASON_LABELS.get(kw, kw)
            if lab not in labels:
                labels.append(lab)
    return labels


def labels_for_en(item, cfg):
    """labels_for 的英文版：同一批关键词命中 -> 英文标签。"""
    text = (item["title"] + " " + (item.get("summary") or "")).lower()
    labels = []
    for kw in cfg["scoring"]["dev_keywords"]:
        if kw.lower() in text:
            lab = REASON_LABELS_EN.get(kw, kw)
            if lab not in labels:
                labels.append(lab)
    return labels


def reason_for(item, cfg, now):
    """从打分信号拼一句推荐理由（只用真实派生出的事实，不编造）：
    T1 信源 -> 官方来源；命中主题关键词 -> 中文标签（去重，最多两个）；
    6/24 小时内发布 -> 新鲜度；只有一条理由时补一条默认理由，保证每卡
    至少有两条可读信息。"""
    parts = []
    if item.get("_tier") == "T1":
        parts.append("官方来源")
    labels = labels_for(item, cfg)
    if labels:
        parts.append("涉及" + "与".join(labels[:2]))
    age_h = (now - item["_pub"]).total_seconds() / 3600.0
    if age_h <= 6:
        parts.append("6 小时内发布")
    elif age_h <= 24:
        parts.append("24 小时内发布")
    if len(parts) < 2:
        parts.append("与本主题相关")
    return " · ".join(parts)


def reason_for_en(item, cfg, now):
    """reason_for 的英文版：同一批打分信号，英文措辞。"""
    parts = []
    if item.get("_tier") == "T1":
        parts.append("Official source")
    labels = labels_for_en(item, cfg)
    if labels:
        parts.append("Covers " + " and ".join(labels[:2]))
    age_h = (now - item["_pub"]).total_seconds() / 3600.0
    if age_h <= 6:
        parts.append("Published within 6 hours")
    elif age_h <= 24:
        parts.append("Published within 24 hours")
    if len(parts) < 2:
        parts.append("Relevant to this topic")
    return " · ".join(parts)


def maybe_llm_rerank(items, site):
    """可选 LLM 打分：三个环境变量缺一即跳过；任何异常都回退规则分。"""
    key = os.environ.get("HOT_LLM_API_KEY", "")
    base = os.environ.get("HOT_LLM_BASE_URL", "").rstrip("/")
    model = os.environ.get("HOT_LLM_MODEL", "")
    if not (key and base and model):
        return items
    cands = items[:30]
    if not cands:
        return items
    try:
        import urllib.request as u
        listing = "\n".join(
            f'{i}. [{c["id"][:8]}] {c["title"]}（{c["source"]}）' for i, c in enumerate(cands))
        audience = site.get("audience", "读者")
        prompt = (f"你是{audience}社区的编辑。给下面每条动态按对{audience}的实用价值"
                  "打 0-100 分（教程、工具、数据、案例、深度分析高分；"
                  "纯资讯、促销低分）。只输出 JSON 数组，形如 "
                  '[{"id": "前8位id", "score": 82}]，不要其他文字。\n' + listing)
        payload = json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
        }).encode("utf-8")
        req = u.Request(base + "/chat/completions", data=payload,
                        headers={"Authorization": "Bearer " + key,
                                 "Content-Type": "application/json"})
        with u.urlopen(req, timeout=60) as r:
            body = json.loads(r.read().decode("utf-8"))
        text = body["choices"][0]["message"]["content"]
        m = re.search(r"\[.*\]", text, re.S)
        if not m:
            return items
        for entry in json.loads(m.group(0)):
            for c in cands:
                if c["id"].startswith(entry.get("id", "x")) and \
                        isinstance(entry.get("score"), (int, float)):
                    c["score"] = max(0, min(100, int(entry["score"])))
                    c["scored_by"] = "llm"
        print("LLM rerank applied to %d items" % len(cands))
    except Exception as e:  # noqa: BLE001 - 任何 LLM 失败都回退规则分
        print("LLM rerank skipped (%s)" % e, file=sys.stderr)
    return items


# ---------------------------------------------------------------- 渲染

LOGO_SVG = """<svg width="44" height="44" viewBox="0 0 48 48" aria-hidden="true">
<defs><linearGradient id="lg" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="#ff6b35"/><stop offset="1" stop-color="#f7b733"/>
</linearGradient></defs>
<rect x="2" y="2" width="44" height="44" rx="11" fill="url(#lg)"/>
<rect x="14" y="14" width="20" height="20" rx="3" transform="rotate(45 24 24)" fill="#fff"/>
<rect x="20" y="20" width="8" height="8" rx="1.5" transform="rotate(45 24 24)" fill="#ff6b35"/>
</svg>"""

CSS = """
/* 设计语言：暖纸底色、青色点缀、细线边框、无渐变；
   侧栏导航、热点条、时间线时间轨、评分徽章均为其组件的静态化移植。品牌与 logo 由本站自己定义。 */
:root{
  --bg:#faf9f6; --bg-sunk:#f3f3ef; --bg-muted:#e9ede9; --well:var(--bg-sunk);
  --surface:#fff; --surface-2:#fdfdfb; --sidebar:#fdfdfb; --daybar:#f0f2ee;
  --ink:#202a30; --ink-2:#303c42; --ink-3:#59656b; --ink-4:#657176;
  --line:#dfe4e1; --line-strong:#d1d9d5; --line-soft:#e9ede9;
  --accent:#176b75; --accent-strong:#0f565e; --accent-ink:#145f68; --accent-soft:rgba(23,107,117,.08); --accent-softer:rgba(23,107,117,.05);
  --note:#526f72; --hot:#b3402a; --hot-soft:rgba(179,64,42,.08);
  --amber:#b8873a; --amber-ink:#7c5a24; --amber-soft:rgba(184,135,58,.1); --ok:#2f7d5c;
  --rank-1:#b3402a; --rank-2:#a3642f; --rank-3:#96702e; --rank-rest:#6b7684;
  --shadow-card:0 1px 2px rgba(32,42,48,.025);
  --shadow-card-hover:0 3px 12px rgba(32,42,48,.055);
  --shadow-thumb:0 1px 2px rgba(28,39,51,.1),0 1px 1px rgba(28,39,51,.04);
  --raised:#ffffff; --selection:rgba(23,107,117,.16); --shadow-soft:0 4px 12px rgba(28,39,51,.06);
  --accent-contrast:#ffffff; --ok-soft:rgba(47,125,92,.1); --ok-ink:#2a6e51;
  --shadow-pop:0 12px 32px rgba(28,39,51,.12); --prose-ink:#26323a;
  --code-bg:#f6f7f4; --code-keyword:#006d77; --code-string:#2f6f44; --code-number:#9a6700;
  --code-title:#6f42c1; --code-variable:#a13d10; --code-meta:#b42348;
  --page-max-wide:max(1200px,calc(270dvh - 236px));
  --page-max-reading:max(1100px,calc(200dvh - 236px));
  --bar-h:48px; color-scheme:light;
}
@media(min-width:700px){:root{--bar-h:0px}}
[data-theme="dark"]{
  color-scheme:dark;
  --bg:#13191c; --bg-sunk:#182024; --bg-muted:#202a2f; --well:color-mix(in oklab, var(--bg-muted) 60%, transparent);
  --surface:#1a2226; --surface-2:#1d272b; --sidebar:#161e21; --daybar:#182024;
  --ink:#e7eceb; --ink-2:#d2dada; --ink-3:#a5b0b3; --ink-4:#89979d;
  --line:rgba(255,255,255,.08); --line-strong:rgba(255,255,255,.12); --line-soft:rgba(255,255,255,.06);
  --accent:#12ccd8; --accent-strong:#0db2bd; --accent-ink:#2ce2e8; --accent-soft:rgba(18,204,216,.12); --accent-softer:rgba(18,204,216,.06);
  --note:#8fb8a8; --hot:#d86a52; --hot-soft:rgba(216,106,82,.12);
  --amber:#d3b26a; --amber-ink:#d3b26a; --amber-soft:rgba(211,178,106,.12); --ok:#5fc79a;
  --rank-1:#d86a52; --rank-2:#d18a5e; --rank-3:#d3b26a; --rank-rest:#7b869a;
  --shadow-card:none; --shadow-card-hover:none;
  --raised:#202a2f; --selection:rgba(18,204,216,.22); --shadow-soft:0 6px 18px rgba(0,0,0,.35);
  --shadow-thumb:0 1px 2px rgba(0,0,0,.45);
  --accent-contrast:#000000; --ok-soft:rgba(95,199,154,.12); --ok-ink:#7fd1ad;
  --shadow-pop:0 16px 40px rgba(0,0,0,.45); --prose-ink:#d7dfdf;
  --code-bg:#10151c; --code-keyword:#78dce8; --code-string:#a9dc76; --code-number:#ffd866;
  --code-title:#ab9df2; --code-variable:#fc9867; --code-meta:#ff6188;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;text-rendering:optimizeLegibility;-webkit-font-smoothing:antialiased;text-autospace:normal}
body{margin:0;background:var(--bg);color:var(--ink);
  font-family:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","HarmonyOS Sans SC","Microsoft YaHei",sans-serif;
  font-size:14px;line-height:1.5}
:root:not([data-theme="dark"]) body:has(.report-shell){background:color-mix(in srgb, var(--bg) 60%, var(--surface))}
::selection{background:var(--selection)}
a{color:inherit;text-decoration:none}
button{cursor:pointer;font:inherit}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:5px}
.num{font-variant-numeric:tabular-nums}
.mono{font-family:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;font-variant-numeric:tabular-nums}

/* ---- 壳：侧栏 / 窄轨 / 主列 / 手机顶栏与底栏 ---- */
.shell{display:flex;min-height:100dvh}
.sidebar,aside.rail{display:none}
.main{flex:1;min-width:0}
/* 列表宽度：桌面撑满主列，上限 max(1200px, 270dvh-236px)，超宽屏再居中 */
.page{max-width:640px;width:100%;margin:0 auto;padding:0 16px 96px}
@media(min-width:700px){
  .page{max-width:var(--page-max-wide);padding:0 20px 48px}
}
@media(min-width:700px){
  aside.rail{display:flex;position:sticky;top:0;height:100dvh;width:64px;flex-shrink:0;
    flex-direction:column;align-items:center;border-right:1px solid var(--line);
    background:var(--sidebar);padding:20px 6px 14px}
}
@media(min-width:941px){
  .page{padding:0 28px 48px}
  aside.rail{display:none}
  .sidebar{display:flex;position:sticky;top:0;height:100dvh;width:180px;flex-shrink:0;
    flex-direction:column;border-right:1px solid var(--line);background:var(--sidebar);
    padding:24px 12px 14px}
}
.brand{display:flex;align-items:center;gap:10px;color:var(--ink)}
.brand b{font-size:20px;font-weight:700;letter-spacing:.01em}
.brand small{display:block;font-size:11px;color:var(--ink-4);font-weight:400}
.nav-sec{margin-top:14px}
.nav-sec h3{margin:0;padding:14px 10px 4px;font-size:11px;font-weight:400;color:var(--ink-4)}
.side-link{display:flex;height:40px;align-items:center;gap:10px;padding:0 10px;border-radius:8px;
  font-size:14px;font-weight:500;color:var(--ink-3)}
.side-link svg{flex-shrink:0}
.side-link:hover{background:var(--bg-sunk);color:var(--ink)}
.side-link.on{background:rgba(23,107,117,.10);font-weight:600;color:var(--ink)}
.side-link.on svg{color:var(--accent)}
.side-foot{margin-top:auto;padding-top:12px}
.side-foot .gh{display:flex;height:34px;align-items:center;justify-content:center;gap:6px;
  border:1px solid var(--line);border-radius:9999px;font-size:12.5px;color:var(--ink-3)}
.side-foot .gh:hover{background:var(--bg-sunk);color:var(--ink)}
.side-foot .theme-btn{width:100%;height:34px;margin-top:8px;border:1px solid var(--line);
  border-radius:9999px;background:transparent;color:var(--ink-3);font-size:12.5px}
.side-foot .theme-btn:hover{background:var(--bg-sunk);color:var(--ink)}
.side-foot .note{margin:10px 4px 0;font-size:11.5px;color:var(--ink-4);text-align:center}
.rail-link{display:flex;width:100%;height:56px;flex-direction:column;align-items:center;justify-content:center;
  gap:3px;border-radius:8px;font-size:11px;font-weight:500;color:var(--ink-3)}
.rail-link:hover{background:var(--bg-sunk);color:var(--ink)}
.rail-link.on{background:rgba(23,107,117,.10);font-weight:600;color:var(--ink)}
[data-theme="dark"] .side-link.on,[data-theme="dark"] .rail-link.on{background:var(--accent-soft)}
.rail-link.on svg{color:var(--accent)}
aside.rail .brand{margin-bottom:12px}

/* 手机顶栏：品牌 + 精选|全部切换 + 外观按钮 */
.topbar{position:sticky;top:0;z-index:30;display:flex;height:var(--bar-h);align-items:center;gap:8px;
  padding:0 8px;background:var(--bg);border-bottom:1px solid var(--line)}
.topbar .brand b{font-size:17px}
.switch{display:flex;margin:0 auto;background:var(--well);border-radius:9999px;padding:2px;box-shadow:inset 0 0 0 1px var(--line-soft)}
.switch a{padding:3px 14px;border-radius:9999px;font-size:13px;font-weight:500;color:var(--ink-3)}
.switch a.on{background:var(--surface);color:var(--ink);font-weight:600;box-shadow:var(--shadow-card)}
.topbar .title{margin:0 auto;font-size:15px;font-weight:600}
.icon-btn{display:inline-flex;width:36px;height:36px;align-items:center;justify-content:center;
  border:0;border-radius:8px;background:transparent;color:var(--ink-3)}
.icon-btn:hover{background:var(--bg-sunk);color:var(--ink)}
.ic-sun,.ic-monitor{display:none}

/* 手机底栏 */
.tabbar{position:fixed;left:0;right:0;bottom:0;z-index:30;display:flex;background:var(--surface);
  border-top:1px solid var(--line);padding-bottom:env(safe-area-inset-bottom)}
.tabbar a{flex:1;display:flex;flex-direction:column;align-items:center;gap:2px;padding:7px 0 6px;
  font-size:11px;font-weight:500;color:var(--ink-3)}
.tabbar a.on{color:var(--accent);font-weight:600}
/* 桌面（≥700px）只留侧栏/窄轨，手机顶栏与底栏隐藏（须放在基础规则之后，否则同优先级后规则覆盖） */
@media(min-width:700px){.topbar,.tabbar{display:none}}

/* ---- 通用组件 ---- */
h1{font-size:24px;font-weight:600;line-height:1.3;margin:22px 0 0}
h2.sec{font-size:19px;font-weight:600;margin:30px 0 12px}
.lede{font-size:13px;color:var(--ink-4);margin:8px 0 0}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow-card)}
.chip{display:inline-flex;align-items:center;height:26px;padding:0 10px;border-radius:9999px;
  border:1px solid var(--line-soft);background:var(--bg-sunk);font-size:12px;color:var(--ink-4)}
button.chip:hover{color:var(--accent);border-color:var(--line-strong)}
.chip.on{background:var(--accent-soft);border-color:transparent;color:var(--accent-ink);font-weight:600}
.tabs{position:relative;display:inline-flex;gap:2px;overflow-x:auto;scrollbar-width:none;
  margin:0;padding:3px;border-radius:9999px;background:var(--well);box-shadow:inset 0 0 0 1px var(--line-soft)}
.tabs::-webkit-scrollbar{display:none}
.tabs .chip{position:relative;z-index:1;flex-shrink:0;height:36px;padding:0 16px;border:0;
  background:transparent;font-size:14px;font-weight:500;color:var(--ink-3);border-radius:9999px}
.tabs .chip:hover{color:var(--ink)}
.tabs .chip.on{color:var(--ink);font-weight:600}
.tabs-thumb{position:absolute;top:3px;bottom:3px;left:3px;width:0;border-radius:9999px;
  background:var(--surface);box-shadow:var(--shadow-thumb),inset 0 0 0 1px var(--line);
  transition:left 300ms cubic-bezier(.25,1,.5,1),width 300ms cubic-bezier(.25,1,.5,1)}
[data-theme="dark"] .tabs-thumb{background:var(--raised)}
[data-theme="dark"] .switch a.on{background:var(--raised)}
/* 筛选行：左侧分类分段控件，右侧搜索框 */
.filter-row{display:flex;flex-wrap:wrap;align-items:center;gap:12px;margin:16px 0 4px}
.filter-row .tabs{max-width:100%}
.search{position:relative;width:100%}
@media(min-width:700px){.search{width:240px;flex-shrink:0}}
.search svg{position:absolute;left:16px;top:50%;transform:translateY(-50%);color:var(--ink-4);pointer-events:none}
.search:focus-within svg{color:var(--ink-3)}
.search input{width:100%;height:42px;border:0;border-radius:9999px;background:var(--well);
  padding:0 40px 0 40px;font:inherit;font-size:16px;color:var(--ink);outline:none;
  box-shadow:inset 0 0 0 1px var(--line-soft)}
@media(min-width:640px){.search input{font-size:14px}}
.search input::placeholder{color:var(--ink-4)}
.search input:hover{box-shadow:inset 0 0 0 1px var(--line-strong)}
.search input:focus{background:var(--surface);box-shadow:0 0 0 3px var(--accent-soft),inset 0 0 0 1px var(--accent)}
.search .clear{position:absolute;right:12px;top:50%;transform:translateY(-50%);
  display:none;width:24px;height:24px;align-items:center;justify-content:center;
  border:0;border-radius:9999px;background:transparent;color:var(--ink-4)}
.search .clear:hover{background:var(--bg-sunk);color:var(--ink)}
.search.has-value .clear{display:inline-flex}
.search kbd{position:absolute;right:16px;top:50%;transform:translateY(-50%);display:none;
  font-family:ui-monospace,Menlo,Consolas,monospace;font-size:10.5px;line-height:16px;
  padding:0 6px;border:1px solid var(--line-strong);border-radius:5px;background:var(--surface);color:var(--ink-4)}
@media(min-width:700px){.search:not(.has-value) kbd{display:block}}
/* 只看未读：独立小开关（首个日期行右侧 / 手机单独一行） */
.toggle-chip{display:inline-flex;min-height:28px;align-items:center;gap:6px;padding:0 12px;
  border-radius:9999px;border:1px solid var(--line-soft);background:var(--bg-sunk);
  font-size:12.5px;font-weight:500;color:var(--ink-3)}
.toggle-chip:hover{color:var(--ink);border-color:var(--line-strong)}
.toggle-chip.on{background:var(--accent-soft);border-color:transparent;color:var(--accent-ink);font-weight:600}
.unread-row{display:flex;justify-content:flex-end;margin:10px 0 2px}
@media(min-width:700px){.unread-row{display:none}}
.well{background:var(--well);box-shadow:inset 0 0 0 1px var(--line-soft);border-radius:14px;padding:14px 16px}
.well .kicker{font-size:12px;font-weight:600;color:var(--accent-ink)}
.well p{margin:6px 0 0;font-size:14.5px;line-height:1.75;color:var(--ink-2)}

/* 评分徽章（按档位着色的小药丸，85+ 红、70+ 青、其余安静） */
.score-pill{display:inline-flex;height:20px;align-items:center;gap:6px;white-space:nowrap;
  border-radius:9999px;padding:0 8px;box-shadow:inset 0 0 0 1px var(--ring,rgba(0,0,0,0))}
.score-pill .lbl{font-size:11px;font-weight:500;opacity:.8}
.score-pill .sep{width:1px;height:10px;background:currentColor;opacity:.25}
.score-pill .num{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  font-size:12.5px;font-weight:700;font-variant-numeric:tabular-nums}
.score-pill.t-hot{background:color-mix(in srgb, var(--hot) 10%, transparent);color:var(--hot);--ring:color-mix(in srgb, var(--hot) 25%, transparent)}
.score-pill.t-acc{background:var(--accent-soft);color:var(--accent);--ring:color-mix(in srgb, var(--accent) 20%, transparent)}
.score-pill.t-quiet{color:var(--ink-4);--ring:var(--line-soft)}
@media(max-width:640px){.score-pill .lbl,.score-pill .sep{display:none}}
/* 精选徽章：琥珀底 + 圆点（不是青色） */
.pick{display:inline-flex;height:18px;align-items:center;gap:4px;padding:0 8px;border-radius:9999px;
  background:var(--amber-soft);color:var(--amber-ink);font-size:11px;font-weight:500}
.pick::before{content:"";width:5px;height:5px;border-radius:9999px;background:currentColor}
/* 当日新到徽章：趋势列的“新”样式 */
.new-pill{display:inline-flex;height:18px;align-items:center;padding:0 6px;border-radius:9999px;
  background:var(--accent-soft);color:var(--accent);font-size:10.5px;font-weight:600;line-height:16px}
.rank{font-weight:800;color:var(--rank-rest)}
.rank.r1{color:var(--rank-1)}.rank.r2{color:var(--rank-2)}.rank.r3{color:var(--rank-3)}

/* ---- 动态卡片（桌面白卡、手机行；来源行 + 标题 + 摘要 + 分类） ---- */
.feed-item{padding:14px 0;border-bottom:1px solid var(--line-soft)}
.feed-item:last-child{border-bottom:0}
@media(min-width:700px){
  .feed-item{padding:15px 18px 14px;background:var(--surface);border:1px solid var(--line);
    border-radius:12px;box-shadow:var(--shadow-card);margin-bottom:12px;
    transition:box-shadow 200ms,border-color 200ms,transform 200ms}
  .feed-item:hover{box-shadow:var(--shadow-card-hover);border-color:var(--line-strong);transform:translateY(-1px)}
}
.fi-head{display:flex;min-height:20px;align-items:center;gap:8px;font-size:12.5px;color:var(--ink-4)}
.fi-head .src{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fi-head .pt{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px}
@media(min-width:700px){.fi-head .pt{display:none}}
.fi-head .sp{margin-left:auto;display:flex;align-items:center;gap:6px;flex-shrink:0}
.star-btn{display:inline-flex;width:44px;height:44px;align-items:center;justify-content:center;
  margin:-11px -12px -11px 0;border:0;border-radius:8px;background:transparent;color:var(--ink-4)}
.star-btn:hover{background:var(--bg-sunk);color:var(--ink-2)}
.star-btn.on{color:var(--accent)}
.star-btn.on svg{fill:currentColor}
@media(min-width:700px){.star-btn{width:26px;height:26px;margin:-1px 0}}
.feed-item h3{margin:6px 0 0;font-size:17px;font-weight:650;line-height:1.5}
@media(min-width:700px){.feed-item h3{line-height:1.55}}
.feed-item.is-read h3 a{color:var(--ink-4)}
.feed-item h3 a:hover{color:var(--accent)}
.feed-item h3 .rank{margin-right:8px;font-size:17px}
.feed-item .sum{margin:4px 0 0;font-size:14.5px;line-height:1.7;color:var(--ink-3);
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
@media(min-width:700px){.feed-item .sum{-webkit-line-clamp:3;font-size:15px;line-height:1.75}}
.fi-foot{margin-top:8px;display:flex;gap:8px;align-items:center}
.fi-foot .when{font-size:12.5px;color:var(--ink-4)}
/* 推荐理由：13px、注色，桌面加顶线与间距 */
.fi-reason{margin-top:4px;font-size:13px;line-height:1.65;color:var(--note);
  display:-webkit-box;-webkit-line-clamp:1;-webkit-box-orient:vertical;overflow:hidden}
@media(min-width:700px){
  .fi-reason{margin-top:12px;padding-top:12px;border-top:1px solid var(--line-soft);
    -webkit-line-clamp:unset;line-height:1.75}
}

/* ---- 热点条（右上热色晕染 + 跳动 live 点 + 排名行） ---- */
.hot-card{position:relative;overflow:hidden;margin:16px 0 0;padding:10px 14px 4px;
  background:radial-gradient(120% 90% at 100% 0%,var(--hot-soft),transparent 55%),var(--surface)}
@media(min-width:700px){.hot-card{margin:18px 0 24px;padding:14px 20px 8px}}
.hot-head{display:flex;align-items:center;justify-content:space-between}
.hot-head h2{display:flex;align-items:center;gap:8px;margin:0;font-size:14px;font-weight:600}
.live{position:relative;display:inline-flex;width:8px;height:8px}
.live .ping{position:absolute;width:100%;height:100%;border-radius:9999px;background:var(--hot);opacity:.4;animation:ping 1.6s ease-out infinite}
.live .dot{position:relative;width:8px;height:8px;border-radius:9999px;background:var(--hot)}
@keyframes ping{0%{transform:scale(1);opacity:.4}80%,100%{transform:scale(2.4);opacity:0}}
.hot-more{display:inline-flex;align-items:center;gap:4px;border:0;background:transparent;
  font-size:12.5px;color:var(--ink-3);padding:6px 0}
.hot-more:hover{color:var(--accent)}
.hot-list{list-style:none;margin:2px 0 0;padding:0}
.hot-row{display:grid;grid-template-columns:20px minmax(0,1fr) 64px 20px;align-items:center;gap:12px;
  padding:7px 8px;margin:0 -8px;border-radius:10px}
.hot-row:hover{background:rgba(243,243,239,.7)}
[data-theme="dark"] .hot-row:hover{background:rgba(32,42,47,.4)}
.hot-row .rank{font-size:14px;font-weight:700;text-align:center}
.hot-row .rank.r1,.hot-row .rank.r2,.hot-row .rank.r3{font-size:15px;font-weight:900}
.hot-row .t{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:14.5px;font-weight:600}
@media(min-width:700px){.hot-row .t{font-size:14px}}
.hot-row:hover .t{color:var(--accent)}
.hot-heat{white-space:nowrap;font-size:12.5px;color:var(--ink-4);text-align:right}
.hot-heat b{font-size:13.5px;font-weight:600;color:var(--ink-2)}
.hot-trend{display:flex;width:20px;justify-content:center;color:var(--ink-4)}
.hot-trend .up{color:var(--hot)}
.hot-trend .flat{color:var(--ink-4)}
/* 手机只留前 3 名进榜，让动态流尽快出现在首屏 */
@media(max-width:639px){.hot-top5 li:nth-child(n+4){display:none}}

/* ---- 时间线（按天分组，桌面时间轨 + 青点，手机灰色日栏） ---- */
.day-head{position:sticky;top:var(--bar-h);z-index:20;display:flex;height:44px;align-items:center;gap:8px;
  margin:0 -16px;padding:0 16px;background:var(--daybar)}
.day-head .dh-name{font-size:14px;font-weight:700}
.day-head .dh-date{font-size:12.5px;color:var(--ink-4)}
.day-head .dh-wd{font-size:12.5px;color:var(--ink-4)}
.day-head .dh-count{margin-left:auto;font-size:12.5px;color:var(--ink-4)}
.day-head .dh-wd-full{display:none}
.day-head .dh-aside{display:none}
.day-head .dh-toggle{display:inline-flex;width:24px;height:24px;align-items:center;justify-content:center;
  flex-shrink:0;border:0;border-radius:9999px;background:transparent;color:var(--ink-4)}
.day-head .dh-toggle:hover{background:var(--bg-sunk);color:var(--ink)}
.day-head .dh-toggle svg{transition:transform 200ms}
.day-sec.collapsed .day-list{display:none}
.day-sec.collapsed .dh-toggle svg{transform:rotate(-90deg)}
@media(min-width:700px){
  .day-head{position:sticky;top:0;height:44px;margin:0;padding:0;background:var(--bg)}
  .day-head .dh-name{display:none}
  .day-head .dh-date{font-size:18px;font-weight:600;color:var(--ink)}
  .day-head .dh-wd{font-size:13px}
  .day-head .dh-wd-short{display:none}
  .day-head .dh-wd-full{display:inline}
  .day-head .dh-count{margin-left:0}
  .day-head .dh-aside{display:block;margin-left:auto}
}
.day-head:not(.is-today) .dh-date{display:none}
@media(min-width:700px){.day-head:not(.is-today) .dh-date{display:inline;font-size:18px;font-weight:600}}
.day-sec{margin-top:8px}
.day-list{list-style:none;margin:0;padding:0}
.slot{padding:14px 0;border-bottom:1px solid var(--line-soft)}
.slot:last-child{border-bottom:0}
.slot .slot-time,.slot .rail{display:none}
@media(min-width:700px){
  .slot{display:grid;grid-template-columns:64px 22px minmax(0,1fr);padding:0 0 12px;border-bottom:0}
  .slot .slot-time{display:block;padding-top:17px;font-family:ui-monospace,Menlo,Consolas,monospace;
    font-size:12.5px;font-weight:600;color:var(--ink-3)}
  .slot .rail{display:block;position:relative;width:auto;height:auto;background:transparent;padding:0;border:0}
  .slot .rail::before{content:"";position:absolute;left:10.5px;top:29px;bottom:-41px;width:1px;background:var(--line-strong)}
  .slot:last-child .rail::before{display:none}
  .slot .rail::after{content:"";position:absolute;left:7.5px;top:25.5px;width:7px;height:7px;
    border-radius:9999px;background:var(--accent);box-shadow:0 0 0 4px var(--bg)}
  .slot .feed-item{margin-bottom:0}
}

.foot{margin-top:36px;padding-top:14px;border-top:1px solid var(--line);font-size:13px;color:var(--ink-4)}
.foot p{margin:0 0 8px}
@media(max-width:699px){.foot{padding-bottom:8px}}
.tip{margin-top:20px;padding-top:16px;border-top:1px dashed var(--line);text-align:center}
.tip-cards{display:flex;flex-wrap:wrap;gap:8px 32px;justify-content:center}
.tip-card{max-width:300px}
.tip-title{font-size:13px;color:var(--ink-3)}
.tip-qr{width:150px;height:150px;border-radius:8px;background:#fff}
.tip-label{font-size:13px;color:var(--ink-3)}
.tip-addr{font-size:12px;color:var(--ink-4);word-break:break-all;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
/* 回到顶部：圆按钮，滚过一屏多再出现（仅桌面） */
.to-top{position:fixed;right:max(24px,env(safe-area-inset-right));bottom:max(24px,env(safe-area-inset-bottom));
  z-index:30;display:none;width:44px;height:44px;align-items:center;justify-content:center;
  border-radius:9999px;border:1px solid var(--line);background:var(--surface);color:var(--ink-2);
  box-shadow:var(--shadow-soft);transition:opacity 200ms,transform 200ms;
  opacity:0;transform:translateY(8px);pointer-events:none}
.to-top.show{opacity:1;transform:none;pointer-events:auto}
.to-top:hover{color:var(--ink)}
@media(min-width:700px){.to-top{display:flex}}
/* 列表到底 */
.feed-end{padding:24px 0;text-align:center;font-size:12px;color:var(--ink-4)}
/* 日报名头：大字名 + 双线，照报纸的版头 */
.masthead{margin-top:24px;padding-bottom:16px;border-bottom:3px double var(--line-strong)}
.masthead .mp-brand{display:flex;align-items:center;gap:14px}
.masthead .mp-meta{margin:10px 0 0;font-size:13px;color:var(--ink-4)}
.masthead .mp-issue{display:inline-flex;height:20px;align-items:center;padding:0 8px;border-radius:9999px;
  background:var(--accent-soft);color:var(--accent-ink);font-size:12px;font-weight:600;margin-left:10px}

/* ---- v9：视觉打磨与新页面（颜色 token 不动） ---- */
/* A2：标题手机 2 行截断；摘要桌面上边距 8px；头部行手机 22px/6px */
@media(max-width:699px){.feed-item h3{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
@media(min-width:700px){.feed-item .sum{margin-top:8px}}
@media(max-width:699px){.fi-head{min-height:22px;gap:6px}}
/* A3：手机隐藏 h1，lede 只留“更新于 …” */
@media(max-width:699px){h1{display:none}.lede-rest{display:none}}
/* A4：手机大标题（与 A3 联动） */
.m-title{display:none}
@media(max-width:699px){.m-title{display:block;font-size:30px;font-weight:800;line-height:1.25;margin:18px 0 0}}
/* A4：顶栏/底栏毛玻璃；顶栏滚动阴影 */
.topbar{background:color-mix(in srgb, var(--bg) 85%, transparent);
  backdrop-filter:blur(20px) saturate(1.5);-webkit-backdrop-filter:blur(20px) saturate(1.5)}
.topbar.scrolled{box-shadow:0 1px 0 var(--line),0 6px 16px rgba(28,39,51,.08)}
.tabbar{background:color-mix(in srgb, var(--surface) 90%, transparent);
  backdrop-filter:blur(20px) saturate(1.5);-webkit-backdrop-filter:blur(20px) saturate(1.5)}
.tabbar-in{display:flex;width:100%;max-width:640px;margin:0 auto}
.tabbar-in a{flex:1}
/* A6：圆点悬停放大；卡片按压态 */
.slot .rail::after{transition:transform 300ms}
.slot:hover .rail::after{transform:scale(1.15)}
.feed-item:active{transform:scale(0.995)}
/* A7：手机 chip 44px；热点条“完整榜单”整行 40px */
@media(max-width:699px){.tabs .chip{height:44px}}
.hot-more{display:flex;min-height:40px;align-items:center;justify-content:center;gap:6px;
  border-top:1px solid var(--line-soft);margin-top:6px;padding:0;font-size:13px;color:var(--ink-3)}
/* A8：减弱动效时关掉动画 */
@media (prefers-reduced-motion: reduce){
  *,*::before,*::after{animation-duration:.01ms !important;animation-iteration-count:1 !important;
    transition-duration:.01ms !important;scroll-behavior:auto !important}
}
/* A10：日报页用更窄的阅读宽度 */
@media(min-width:700px){.page.page-reading{max-width:var(--page-max-reading)}}
/* B1：热点榜头条大卡 / 次卡 / Delta / 方法说明 */
.hot-hero{padding:18px 20px 16px;margin:16px 0 0}
.hot-hero-top{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.no-tag{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;font-weight:800;
  letter-spacing:.06em;color:var(--rank-1)}
.hot-badge{display:inline-flex;height:18px;align-items:center;padding:0 8px;border-radius:9999px;
  font-size:11px;font-weight:600}
.hot-badge.b-new{background:var(--accent-soft);color:var(--accent)}
.hot-badge.b-hot{background:var(--hot-soft);color:var(--hot)}
.hot-badge.b-up{background:var(--amber-soft);color:var(--amber-ink)}
.hot-hero h2{margin:10px 0 0;font-size:20px;font-weight:700;line-height:1.45}
.hot-hero h2 a:hover{color:var(--accent)}
.hot-hero-meta{margin:6px 0 0;font-size:12.5px;color:var(--ink-4)}
.hot-hero-latest{margin:10px 0 0;font-size:14px;line-height:1.7;color:var(--ink-2)}
.hot-hero-latest .k{font-size:12px;font-weight:600;color:var(--accent-ink);margin-right:6px}
.hot-hero-foot{display:flex;align-items:flex-end;gap:14px;margin-top:14px;padding-top:12px;border-top:1px solid var(--line-soft)}
.hot-big{font-size:13px;color:var(--ink-4)}
.hot-big b{font-size:34px;font-weight:800;line-height:1;color:var(--ink);margin-right:4px;
  font-variant-numeric:tabular-nums}
.hot-hero-foot .score-pill{margin-left:auto}
.hot-sub-grid{display:grid;gap:12px;margin-top:12px}
@media(min-width:700px){.hot-sub-grid{grid-template-columns:1fr 1fr}}
.hot-sub{padding:14px 16px}
.hot-sub-top{display:flex;align-items:center;gap:8px}
.hot-sub h3{margin:8px 0 0;font-size:16px;font-weight:650;line-height:1.5}
.hot-sub h3 a:hover{color:var(--accent)}
.hot-sub-meta{margin:4px 0 0;font-size:12.5px;color:var(--ink-4)}
.hot-sub-foot{display:flex;align-items:center;gap:10px;margin-top:10px}
.hot-num{font-size:12.5px;color:var(--ink-4)}
.hot-num b{font-size:16px;font-weight:700;color:var(--ink-2);font-variant-numeric:tabular-nums}
.hot-delta{font-size:12.5px;font-weight:600;white-space:nowrap;font-variant-numeric:tabular-nums}
.hot-delta.up{color:var(--hot)}
.hot-delta.down{color:var(--ink-4)}
.hot-delta.new{color:var(--accent)}
.hot-delta.flat{color:var(--ink-4)}
.hot-row{grid-template-columns:20px minmax(0,1fr) 64px 56px 20px}
.hot-row .hot-delta{text-align:right}
.hot-method{margin-top:20px}
.hot-method p{margin:6px 0 0;font-size:13.5px;line-height:1.75;color:var(--ink-3)}
/* B19：卡片式空状态 */
.empty-state{margin:24px 0;padding:32px 20px;text-align:center;
  background:var(--surface);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow-card)}
.empty-icon{display:flex;justify-content:center;color:var(--ink-4);margin-bottom:12px}
.empty-title{margin:0;font-size:16px;font-weight:650}
.empty-text{margin:8px 0 0;font-size:13.5px;color:var(--ink-4)}
.empty-actions{display:flex;gap:10px;justify-content:center;margin-top:18px;flex-wrap:wrap}
.empty-btn{display:inline-flex;min-height:36px;align-items:center;padding:0 18px;border-radius:9999px;
  border:1px solid var(--line-strong);background:var(--surface);font-size:13.5px;font-weight:500;color:var(--ink-2)}
.empty-btn:hover{border-color:var(--accent);color:var(--accent)}
.empty-btn.primary{background:var(--accent);border-color:transparent;color:var(--accent-contrast);font-weight:600}
.empty-btn.primary:hover{color:var(--accent-contrast);opacity:.9}
/* B14：手机搜索浮层（触发按钮只在手机显示） */
.search-trigger{display:flex;width:100%;height:42px;align-items:center;gap:10px;padding:0 16px;
  border:0;border-radius:9999px;background:var(--well);box-shadow:inset 0 0 0 1px var(--line-soft);
  font-size:16px;color:var(--ink-4);text-align:left}
@media(min-width:700px){.search-trigger{display:none}}
@media(max-width:699px){.filter-row .search{display:none}}
.search-overlay{position:fixed;inset:0;z-index:60;overflow-y:auto;background:var(--bg);padding:0 16px 48px}
.search-overlay .overlay-bar{position:sticky;top:0;z-index:1;display:flex;align-items:center;gap:8px;
  padding:12px 0;background:color-mix(in srgb, var(--bg) 90%, transparent);
  backdrop-filter:blur(20px) saturate(1.5);-webkit-backdrop-filter:blur(20px) saturate(1.5)}
.overlay-search{flex:1}
.overlay-sec{margin-top:20px}
.overlay-sec h3{margin:0 0 10px;font-size:13px;font-weight:600;color:var(--ink-4)}
.overlay-sec .recent-row{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.overlay-sec .recent-row button{flex:1;text-align:left}
.overlay-sec .recent-clear{font-size:12.5px;color:var(--ink-4);border:0;background:transparent;padding:4px 0}
.overlay-sec .recent-clear:hover{color:var(--accent)}
.overlay-cats{display:flex;flex-wrap:wrap;gap:8px}
.overlay-hot{list-style:none;margin:0;padding:0}
.overlay-hot li{border-bottom:1px solid var(--line-soft)}
.overlay-hot li:last-child{border-bottom:0}
.overlay-hot a{display:flex;gap:10px;align-items:baseline;padding:10px 0;font-size:14.5px;font-weight:600}
.overlay-hot a:hover{color:var(--accent)}
.overlay-hot .rank{flex-shrink:0}
/* B15：三向主题切换（带滑动 thumb） */
.theme-seg{position:relative;display:inline-flex;gap:2px;padding:3px;border-radius:9999px;
  background:var(--well);box-shadow:inset 0 0 0 1px var(--line-soft)}
.theme-seg button{position:relative;z-index:1;display:inline-flex;height:36px;align-items:center;gap:6px;
  padding:0 14px;border:0;border-radius:9999px;background:transparent;font-size:13.5px;font-weight:500;color:var(--ink-3)}
.theme-seg button.on{color:var(--ink);font-weight:600}
.theme-seg-thumb{position:absolute;top:3px;bottom:3px;left:3px;width:0;border-radius:9999px;
  background:var(--surface);box-shadow:var(--shadow-thumb),inset 0 0 0 1px var(--line);
  transition:left 300ms cubic-bezier(.25,1,.5,1),width 300ms cubic-bezier(.25,1,.5,1)}
[data-theme="dark"] .theme-seg-thumb{background:var(--raised)}
/* B4/B6：我的页行 + 红点 */
.more-sec{margin-top:24px}
.more-sec h2{margin:0 0 8px;font-size:15px;font-weight:600}
.more-row{display:flex;align-items:center;gap:12px;width:100%;min-height:52px;padding:10px 14px;
  border:0;border-bottom:1px solid var(--line-soft);background:var(--surface);text-align:left;
  font-size:14.5px;font-weight:500;color:var(--ink)}
.more-row:first-of-type{border-top:1px solid var(--line-soft)}
.more-row:hover{background:var(--bg-sunk)}
.more-row svg{color:var(--ink-4);flex-shrink:0}
.more-row .m-label{flex:1}
.more-row .m-val{font-size:13px;color:var(--ink-4);font-weight:400}
.more-row .m-arrow{color:var(--ink-4)}
.dot-red{position:relative;display:inline-flex;width:8px;height:8px}
.dot-red::after{content:"";width:8px;height:8px;border-radius:9999px;background:var(--hot)}
.more-note{margin:10px 0 0;font-size:13px;line-height:1.7;color:var(--ink-4)}
.more-note a{color:var(--accent);text-decoration:underline}
/* B6/B8：更新日志与存档 */
.cl-item{padding:16px 0;border-bottom:1px solid var(--line-soft)}
.cl-item:last-child{border-bottom:0}
.cl-item h3{margin:0;font-size:16px;font-weight:650}
.cl-item .cl-date{font-size:12.5px;color:var(--ink-4);margin:4px 0 0}
.cl-item ul{margin:8px 0 0;padding-left:18px;font-size:14px;line-height:1.75;color:var(--ink-2)}
.arch-month{margin-top:20px}
.arch-month h3{margin:0 0 8px;font-size:15px;font-weight:600}
.arch-list{list-style:none;margin:0;padding:0}
.arch-list li{border-bottom:1px solid var(--line-soft)}
.arch-list li:last-child{border-bottom:0}
.arch-list a{display:flex;align-items:baseline;gap:10px;padding:10px 0;font-size:14.5px}
.arch-list a:hover{color:var(--accent)}
.arch-list .a-date{font-weight:600}
.arch-list .a-issue{font-size:12.5px;color:var(--ink-4)}
.arch-list .a-count{margin-left:auto;font-size:12.5px;color:var(--ink-4)}
/* 日报上下期导航 */
.daily-nav{display:flex;justify-content:space-between;gap:12px;margin-top:28px;padding-top:16px;border-top:1px solid var(--line)}
.daily-nav a{display:inline-flex;align-items:center;gap:6px;font-size:14px;font-weight:500;color:var(--ink-2)}
.daily-nav a:hover{color:var(--accent)}
.daily-nav .dn-next{margin-left:auto}
/* B3：收藏页下架条目置灰 */
.starred-item.is-gone{opacity:.55}
.starred-item .gone-tag{display:inline-flex;height:18px;align-items:center;padding:0 8px;border-radius:9999px;
  background:var(--bg-muted);color:var(--ink-4);font-size:11px;font-weight:500}
.starred-item .starred-at{font-size:12.5px;color:var(--ink-4)}
/* B13：同事件归组展开 */
.slot .group-toggle{grid-column:3;justify-self:start;margin:2px 0 0;padding:4px 10px;border:1px solid var(--line-soft);
  border-radius:9999px;background:var(--bg-sunk);font-size:12.5px;color:var(--ink-3)}
.slot .group-toggle:hover{color:var(--accent);border-color:var(--line-strong)}
.slot .group-extra{grid-column:3;margin-top:8px}
.group-extra-list{list-style:none;margin:0;padding:0}
.group-extra-list li{display:flex;gap:10px;align-items:baseline;padding:7px 0;border-top:1px solid var(--line-soft)}
.group-extra-list li:first-child{border-top:0}
.group-extra-list a{font-size:13.5px;font-weight:500}
.group-extra-list a:hover{color:var(--accent)}
.group-extra-list .ge-time{margin-left:auto;font-size:12px;color:var(--ink-4);white-space:nowrap}
/* B16：卡片标签 */
.fi-tags{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.fi-tags .tag{font-size:12px;color:var(--accent-ink);background:var(--accent-softer);
  border-radius:9999px;padding:2px 8px}
.fi-tags .tag:hover{background:var(--accent-soft)}
/* 详情页（items/:id）：阅读宽度 + 大标题 + 导读 + 操作行 */
.item-back{display:inline-flex;align-items:center;gap:6px;margin:4px 0 14px;padding:6px 12px 6px 8px;
  border:1px solid var(--line-soft);border-radius:9999px;background:var(--surface);
  font-size:13.5px;color:var(--ink-3)}
.item-back:hover{color:var(--accent);border-color:var(--line-strong)}
.breadcrumb{display:flex;flex-wrap:wrap;align-items:center;gap:6px;font-size:13px;color:var(--ink-4);margin:0 0 14px}
.breadcrumb a{color:var(--ink-3);text-decoration:none}
.breadcrumb a:hover{color:var(--accent);text-decoration:underline}
.breadcrumb .bc-sep{color:var(--ink-4)}
.item-meta{display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:13px;color:var(--ink-4);margin-bottom:12px}
.item-meta .src{font-weight:600;color:var(--ink-2)}
.item-meta a.cat-link{color:var(--ink-3);text-decoration:none;border:1px solid var(--line);border-radius:999px;padding:1px 9px}
.item-meta a.cat-link:hover{color:var(--accent);border-color:var(--accent)}
.item-h1{font-size:32px;line-height:1.35;margin:0 0 10px}
.item-en-title{font-size:15px;line-height:1.6;color:var(--ink-4);margin:0 0 16px}
.item-guide{margin:16px 0}
.item-guide p{font-size:18px;line-height:1.7;margin:0}
.item-guide .guide-note{font-size:13px;color:var(--ink-4);margin-bottom:6px}
.item-guide p.item-context{font-size:13.5px;line-height:1.7;color:var(--ink-4);margin-top:8px}
.item-actions{display:flex;flex-wrap:wrap;gap:10px;margin:18px 0}
.item-open-btn{display:inline-flex;align-items:center;gap:8px;min-height:44px;padding:0 20px;
  border-radius:9999px;background:var(--accent);color:#fff;font-size:15px;font-weight:600}
.item-open-btn:hover{background:var(--accent-strong)}
.item-open-btn:visited,.item-open-btn:active{color:#fff}
.item-ghost-btn{display:inline-flex;align-items:center;gap:6px;min-height:44px;padding:0 16px;
  border-radius:9999px;border:1px solid var(--line-strong);background:var(--surface);
  font-size:14px;color:var(--ink-2)}
.item-ghost-btn:hover{border-color:var(--accent);color:var(--accent)}
.item-ghost-btn.on{color:var(--accent);border-color:var(--accent)}
.item-source-line{font-size:13.5px;color:var(--ink-4);margin:6px 0 16px}
.item-source-line b{color:var(--ink-2)}
.item-sec{margin-top:28px}
.item-sec h2{font-size:17px;margin:0 0 10px}
.item-related-list{display:flex;flex-direction:column;gap:10px}
.item-related-list a{font-size:14.5px;font-weight:500;line-height:1.5}
.item-related-list a:hover{color:var(--accent)}
.item-related-list .rel-meta{font-size:12.5px;color:var(--ink-4)}
@media(max-width:699px){.item-h1{font-size:26px}}
/* B2：加载更多 */
.load-more-wrap{text-align:center;padding:16px 0 4px}
.load-more-btn{display:inline-flex;min-height:40px;align-items:center;gap:8px;padding:0 22px;
  border-radius:9999px;border:1px solid var(--line-strong);background:var(--surface);
  font-size:14px;font-weight:500;color:var(--ink-2)}
.load-more-btn:hover{border-color:var(--accent);color:var(--accent)}
.load-more-btn:disabled{opacity:.6;cursor:default}
.load-more-btn .spin{width:14px;height:14px;border:2px solid var(--line-strong);border-top-color:var(--accent);
  border-radius:9999px;animation:spin 0.8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.load-more-state{margin:10px 0 0;font-size:12.5px;color:var(--ink-4)}
/* B2/B17：搜索结果区 */
.search-results-head{display:flex;align-items:baseline;gap:10px;margin:16px 0 4px}
.search-results-head h2{margin:0;font-size:17px;font-weight:600}
.search-results-head .sr-count{font-size:13px;color:var(--ink-4)}
/* C3：页脚链接行 */
.foot-links{display:flex;flex-wrap:wrap;gap:4px 16px;margin-top:4px;font-size:13px}
.foot-links a{color:var(--ink-3)}
.foot-links a:hover{color:var(--accent)}
/* 官方标记：T1 信源卡片头部的小标签 */
.off-tag{display:inline-flex;height:18px;align-items:center;padding:0 6px;border-radius:9999px;
  background:var(--accent-soft);color:var(--accent);font-size:11px;font-weight:600}
"""


def esc(s):
    return html.escape(s or "", quote=True)


def _L(lang, zh, en):
    """双语渲染：lang=='en' 取英文，否则取中文。中文分支永远返回原文字面量，
    保证中文输出与单语版一字不差。"""
    return en if lang == "en" else zh


def _name(site, lang):
    """站点名：英文版用 name_en（无则回退中文名），中文版永远用中文名。"""
    if lang == "en":
        return site.get("name_en") or site.get("name", "HOT")
    return site.get("name", "HOT")


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _no_cjk_keys(d):
    """去掉含中文字符的键（英文版内嵌 JSON 用：JS 只按英文关键词匹配标题）。"""
    return {k: v for k, v in d.items() if not _CJK_RE.search(k)}


def _no_cjk_list(xs):
    """去掉含中文字符的元素（英文版内嵌 JSON 用）。"""
    return [x for x in xs if not _CJK_RE.search(str(x))]


# 已下线信源的旧中文名 -> 英文名（英文版存档页渲染信源标签用）
SOURCE_NAMES_EN = {
    "Hacker News 最新": "Hacker News",
    "Hacker News 首页": "Hacker News",
    "Medium Tools 标签": "Medium Tools",
}


WEEKDAYS = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
WEEKDAYS_SHORT = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
WEEKDAYS_EN = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
WEEKDAYS_SHORT_EN = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MONTHS_SHORT_EN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                   "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONTHS_EN = ["January", "February", "March", "April", "May", "June",
             "July", "August", "September", "October", "November", "December"]

# 线性描边小图标（feather 风格；不引入任何外部资源）
ICONS = {
    "zap": '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
    "list": '<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/>'
            '<line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/>'
            '<line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/>',
    "trend": '<polyline points="23 6 13.5 15.5 8.5 10.5 1 18"/><polyline points="17 6 23 6 23 12"/>',
    "doc": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>'
           '<polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/>'
           '<line x1="16" y1="17" x2="8" y2="17"/>',
    "code": '<polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/>',
    "bookmark": '<path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/>',
    "search": '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
    "chevron-down": '<polyline points="6 9 12 15 18 9"/>',
    "trend-up": '<polyline points="23 6 13.5 15.5 8.5 10.5 1 18"/><polyline points="17 6 23 6 23 12"/>',
    "trend-down": '<polyline points="23 18 13.5 8.5 8.5 13.5 1 6"/><polyline points="17 18 23 18 23 12"/>',
    "minus": '<line x1="5" y1="12" x2="19" y2="12"/>',
    "arrow-up": '<line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/>',
    "monitor": '<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/>'
               '<line x1="12" y1="17" x2="12" y2="21"/>',
    "user": '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/>'
            '<circle cx="12" cy="7" r="4"/>',
    "rss": '<path d="M4 11a9 9 0 0 1 9 9"/><path d="M4 4a16 16 0 0 1 16 16"/>'
           '<circle cx="5" cy="19" r="1"/>',
    "message": '<path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/>',
    "x": '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
    "calendar": '<rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/>'
                '<line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/>',
    "check": '<polyline points="20 6 9 17 4 12"/>',
    "moon": '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
    "sun": '<circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/>'
           '<line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/>'
           '<line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/>'
           '<line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/>'
           '<line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/>',
    "globe": '<circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/>'
             '<path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/>',
}


def icon(name, size=17):
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" '
            f'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            f'stroke-linejoin="round" aria-hidden="true">{ICONS[name]}</svg>')


def score_pill(score, lang="zh"):
    """AIHOT Score 的分档药丸：85+ 红、70+ 青、其余安静；手机只留数字。"""
    tier = "t-hot" if score >= 85 else ("t-acc" if score >= 70 else "t-quiet")
    lbl = _L(lang, "评分", "Score")
    return (f'<span class="score-pill {tier}" title="{lbl} {score}/100">'
            f'<span class="lbl">{lbl}</span><span class="sep"></span>'
            f'<span class="num">{score}</span></span>')


def _pub_dt(it):
    pub = it.get("_pub")
    if pub is None:  # daily.json 里的条目只有 ISO 字符串，没有 _pub
        pub = datetime.fromisoformat(it["published"])
        if pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
    return pub


def feed_item(it, rank=None, badge=False, base="", lang="zh"):
    """AIHOT FeedItem 的静态版：来源行 + 标题 + 一句话简介 + 分类 + 推荐理由 + 星标。
    中文渲染优先显示中文标题与中文简介（zh_title/zh_oneliner）；英文渲染用
    en_title（缺失回退原标题）与 en_oneliner（缺失只显示标题与链接，绝不回退
    中文简介）。base 是到站根的目录前缀（'' 或 '../'，日报存档页用）。"""
    pub = _pub_dt(it)
    rank_html = ""
    if rank:
        cls = "r1" if rank == 1 else ("r2" if rank == 2 else ("r3" if rank == 3 else ""))
        rank_html = f'<span class="rank {cls}">{rank}</span>'
    badge_html = (f'<span class="pick">{_L(lang, "精选", "Featured")}</span>'
                    if badge else "")
    new_html = (f'<span class="new-pill">{_L(lang, "新", "New")}</span>'
                if it.get("is_new") else "")
    off_html = (f'<span class="off-tag">{_L(lang, "官方", "Official")}</span>'
                if it.get("_tier") == "T1" else "")
    reason_html = (f'<p class="fi-reason">{_L(lang, "推荐理由：", "Why this: ")}'
                   f'{esc(it["reason"])}</p>'
                   if it.get("reason") else "")
    tags_html = ""
    tags = it.get("tags") or []
    if tags:
        tags_html = ('<div class="fi-tags">' + "".join(
            f'<a class="tag" href="{base}topics/{TAG_SLUGS_ALL.get(t, t)}.html">#{esc(t)}</a>'
            for t in tags[:3]) + '</div>')
    if lang == "en":
        title = it.get("en_title") or it["title"]
        summary = it.get("en_oneliner") or ""
    else:
        title = it.get("zh_title") or it["title"]
        summary = it.get("zh_oneliner") or ""
    en_text = it.get("en_title") or it["title"]
    return (f'<article class="feed-item" data-id="{esc(it["id"])}" data-category="{esc(it["category"])}"'
            f' data-official="{"1" if it.get("_tier") == "T1" else "0"}"'
            f' data-en="{esc(en_text)}">'
            f'<header class="fi-head"><span class="src">{esc(it["source"])}</span>{off_html}'
            f'<time class="pt">· {esc(pub.astimezone(CST).strftime("%H:%M"))}</time>'
            f'{badge_html}{new_html}'
            f'<span class="sp">{score_pill(it["score"], lang)}'
            f'<button type="button" class="star-btn" aria-label="{_L(lang, "收藏", "Save")}" title="{_L(lang, "收藏", "Save")}">'
            f'{icon("bookmark", 16)}</button></span></header>'
            f'<h3>{rank_html}<a href="{base}items/{esc(it["id"])}.html">{esc(title)}</a></h3>'
            + (f'<p class="sum">{esc(summary)}</p>' if summary else "")
            + f'<div class="fi-foot"><button type="button" class="chip cat" data-filter="{esc(it["category"])}">'
            f'{esc(it["category_label"])}</button>'
            f'<span class="when">{esc(fmt_cst_en(pub) if lang == "en" else fmt_cst(pub))}</span></div>'
            + tags_html
            + reason_html
            + "</article>")


def hot_delta_html(it, lang="zh"):
    """Delta：对照上一轮热度（prev_hot_score），带 %；首次上榜标“新”。"""
    prev = it.get("prev_hot_score")
    cur = it.get("hot_score")
    if prev is None or cur is None:
        return f'<span class="hot-delta new">{_L(lang, "新", "New")}</span>'
    if prev <= 0:
        return '<span class="hot-delta flat">–</span>'
    d = (cur - prev) / prev * 100.0
    if abs(d) < 0.5:
        return '<span class="hot-delta flat">–</span>'
    cls = "up" if d > 0 else "down"
    arrow = "▲" if d > 0 else "▼"
    return f'<span class="hot-delta {cls}">{arrow} {abs(d):.0f}%</span>'


def hot_badges(it, lang="zh"):
    """头条/次卡徽章：热度 ≥90 为“爆”，首次上榜为“新”，名次上升为“发酵中”。"""
    out = []
    if it.get("trend") == "new":
        out.append(f'<span class="hot-badge b-new">{_L(lang, "新", "New")}</span>')
    if (it.get("hot_score") or 0) >= 90:
        out.append(f'<span class="hot-badge b-hot">{_L(lang, "爆", "Hot")}</span>')
    if it.get("trend") == "up":
        out.append(f'<span class="hot-badge b-up">{_L(lang, "发酵中", "Rising")}</span>')
    return "".join(out[:2])


def hot_row(it, rank, pad=False, lang="zh"):
    """AIHOT HotTopics 的排名行：彩色名次 + 标题 + 热度分 + Delta + 趋势（升/降/新/持平）。"""
    cls = "r1" if rank == 1 else ("r2" if rank == 2 else ("r3" if rank == 3 else ""))
    num = f"{rank:02d}" if pad else str(rank)
    trend = it.get("trend", "same")
    if trend == "up":
        trend_html = f'<span class="hot-trend"><span class="up" title="{_L(lang, "热度上升", "Rising")}">{icon("trend-up", 14)}</span></span>'
    elif trend == "down":
        trend_html = f'<span class="hot-trend"><span title="{_L(lang, "热度回落", "Cooling")}">{icon("trend-down", 14)}</span></span>'
    elif trend == "new":
        trend_html = f'<span class="hot-trend"><span class="new-pill">{_L(lang, "新", "New")}</span></span>'
    else:
        trend_html = f'<span class="hot-trend"><span class="flat" title="{_L(lang, "热度持平", "Steady")}">{icon("minus", 14)}</span></span>'
    return (f'<li><a class="hot-row" href="items/{esc(it["id"])}.html">'
            f'<span class="rank {cls}">{num}</span>'
            f'<span class="t">{esc((it.get("en_title") or it["title"]) if lang == "en" else (it.get("zh_title") or it["title"]))}</span>'
            f'<span class="hot-heat"><b class="num">{round(it["hot_score"])}</b> {_L(lang, "热度", "Heat")}</span>'
            f'{hot_delta_html(it, lang)}'
            f'{trend_html}'
            f'</a></li>')

THEME_BOOT = """<script>(function(){try{var k='__SLUG__-theme';function sys(){return window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';}function apply(t){document.documentElement.setAttribute('data-theme',t==='dark'?'dark':'light');}var saved=localStorage.getItem(k);if(saved==='dark'||saved==='light'){apply(saved);}else{apply(sys());var mq=window.matchMedia&&matchMedia('(prefers-color-scheme: dark)');if(mq&&mq.addEventListener){mq.addEventListener('change',function(){try{if(!localStorage.getItem(k))apply(sys());}catch(e){}});}}}catch(e){}})();</script>"""

SCRIPT = """
<script>
(function(){
var LS_READ='__SLUG__-read',LS_STAR='__SLUG__-starred',LS_STAR_META='__SLUG__-starred-meta',
    LS_THEME='__SLUG__-theme',LS_RECENT='__SLUG__-recent-search',LS_CL_READ='__SLUG__-changelog-read';
function loadSet(k){try{return new Set(JSON.parse(localStorage.getItem(k)||'[]'));}catch(e){return new Set();}}
function saveSet(k,s){try{localStorage.setItem(k,JSON.stringify(Array.from(s)));}catch(e){}}
function loadObj(k){try{return JSON.parse(localStorage.getItem(k)||'{}')||{};}catch(e){return {};}}
function saveObj(k,o){try{localStorage.setItem(k,JSON.stringify(o));}catch(e){}}
var readSet=loadSet(LS_READ),starSet=loadSet(LS_STAR),starMeta=loadObj(LS_STAR_META);
function sysTheme(){return window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';}
function currentTheme(){var s=null;try{s=localStorage.getItem(LS_THEME);}catch(e){}return (s==='dark'||s==='light')?s:'system';}
function applyTheme(mode){
  var t=mode==='system'?sysTheme():mode;
  var done=function(){
    document.documentElement.setAttribute('data-theme',t);
    try{
      if(mode==='system'){localStorage.removeItem(LS_THEME);}
      else{localStorage.setItem(LS_THEME,mode);}
    }catch(e){}
    syncThemeUI();
  };
  if(document.startViewTransition){try{document.startViewTransition(done);return;}catch(e){}}
  done();
}
function syncThemeUI(){
  var mode=currentTheme();
  document.querySelectorAll('.theme-cycle').forEach(function(b){
    b.setAttribute('data-mode',mode);
    var ic=b.querySelector('.ic-moon'),is=b.querySelector('.ic-sun'),im=b.querySelector('.ic-monitor');
    if(ic)ic.style.display=mode==='dark'?'inline-flex':'none';
    if(is)is.style.display=mode==='light'?'inline-flex':'none';
    if(im)im.style.display=mode==='system'?'inline-flex':'none';
    b.setAttribute('aria-label','外观：'+(mode==='dark'?'深色':mode==='light'?'浅色':'跟随系统')+'（点击切换）');
  });
  document.querySelectorAll('.theme-seg button').forEach(function(b){
    b.classList.toggle('on',b.getAttribute('data-theme-opt')===mode);
  });
  moveThemeThumb();
}
document.querySelectorAll('.theme-btn').forEach(function(b){b.addEventListener('click',function(){
  var order=['system','dark','light'],cur=currentTheme();
  applyTheme(order[(order.indexOf(cur)+1)%order.length]);
});});
document.querySelectorAll('.theme-seg button').forEach(function(b){b.addEventListener('click',function(){
  applyTheme(b.getAttribute('data-theme-opt'));
});});
/* 三向切换的滑动 thumb：量一下当前选中项的位置 */
var themeSegEl=document.querySelector('.theme-seg');
var themeThumb=document.getElementById('themeSegThumb');
function moveThemeThumb(){
  if(!themeSegEl||!themeThumb)return;
  var on=themeSegEl.querySelector('button.on');
  if(!on){themeThumb.style.width='0px';return;}
  themeThumb.style.left=(on.offsetLeft)+'px';
  themeThumb.style.width=(on.offsetWidth)+'px';
}
window.addEventListener('resize',moveThemeThumb);
window.addEventListener('load',moveThemeThumb);
syncThemeUI();
/* 已读：点开标题即记已读，标题变灰；星标：本地收藏，可再筛出来。
   bindFeedItem 供动态加载的卡片复用（B2 分页/搜索结果）。 */
function bindFeedItem(el){
  if(el.getAttribute('data-bound'))return;
  el.setAttribute('data-bound','1');
  var id=el.getAttribute('data-id');
  if(!id)return;
  if(readSet.has(id))el.classList.add('is-read');
  var star=el.querySelector('.star-btn');
  if(star){
    if(starSet.has(id)){star.classList.add('on');star.setAttribute('aria-label','取消收藏');star.title='取消收藏';}
    star.addEventListener('click',function(){
      if(starSet.has(id)){
        starSet.delete(id);delete starMeta[id];
        star.classList.remove('on');star.setAttribute('aria-label','收藏');star.title='收藏';
      }else{
        starSet.add(id);
        /* 收藏快照：标题/链接/来源/时间，供收藏页离线展示与下架置灰用 */
        var a=el.querySelector('h3 a'),src=el.querySelector('.fi-head .src');
        starMeta[id]={title:a?a.textContent.trim():'',link:a?a.getAttribute('href'):'',
          source:src?src.textContent.trim():'',at:new Date().toISOString()};
        star.classList.add('on');star.setAttribute('aria-label','取消收藏');star.title='取消收藏';
      }
      saveSet(LS_STAR,starSet);saveObj(LS_STAR_META,starMeta);applyFilters();
    });
  }
  var a=el.querySelector('h3 a');
  if(a)a.addEventListener('click',function(){
    if(!readSet.has(id)){readSet.add(id);saveSet(LS_READ,readSet);el.classList.add('is-read');applyFilters();}
  });
}
document.querySelectorAll('.feed-item').forEach(bindFeedItem);
/* 筛选状态：分类 + 只看收藏 + 只看未读 + 搜索词，四者叠加 */
var state={cat:'all',star:false,unread:false,q:''};
function itemVisible(el){
  var id=el.getAttribute('data-id')||'';
  if(state.cat==='official'&&el.getAttribute('data-official')!=='1')return false;
  if(state.cat!=='all'&&state.cat!=='starred'&&state.cat!=='official'&&el.getAttribute('data-category')!==state.cat)return false;
  if(state.cat==='starred'&&!starSet.has(id))return false;
  if(state.star&&!starSet.has(id))return false;
  if(state.unread&&readSet.has(id))return false;
  if(state.q){
    var t=((el.textContent||'')+' '+(el.getAttribute('data-en')||'')).toLowerCase();
    if(t.indexOf(state.q)===-1)return false;
  }
  return true;
}
function applyFilters(){
  /* 有搜索词时进入全量搜索模式（B2/B17）：对 data/days/ 30 天分块检索并排序，
     隐藏正常的精选/热点/时间线，显示搜索结果区。 */
  if(state.q){enterSearchMode();return;}
  exitSearchMode();
  var hot=document.getElementById('hot');
  if(hot)hot.style.display=(state.cat==='all')?'':'none';
  var shown=0;
  document.querySelectorAll('#featured .feed-item').forEach(function(el){
    var ok=itemVisible(el);el.style.display=ok?'':'none';if(ok)shown++;
  });
  document.querySelectorAll('#timeline .slot').forEach(function(li){
    var card=li.querySelector('.feed-item');
    var ok=card?itemVisible(card):true;
    li.style.display=ok?'':'none';if(ok)shown++;
  });
  document.querySelectorAll('#timeline .day-sec').forEach(function(sec){
    var vis=sec.querySelectorAll('.slot:not([style*="none"])').length;
    sec.style.display=vis?'':'none';
  });
  var nr=document.getElementById('noResult');
  if(nr){
    nr.hidden=!!shown;nr.style.display='';
    var t=document.getElementById('noResultTitle'),x=document.getElementById('noResultText');
    if(state.cat==='starred'||state.star){
      if(t)t.textContent='还没有收藏';
      if(x)x.textContent='去点卡片右上角的书签，喜欢的动态就会出现在这里。';
    }else if(state.unread){
      if(t)t.textContent='这批都读过了';
      if(x)x.textContent='关掉「只看未读」可以看到全部动态。';
    }else if(state.q){
      if(t)t.textContent='没有匹配「'+state.q+'」的动态。';
      if(x)x.textContent='换个关键词试试，或者清除搜索看看全部。';
    }else{
      if(t)t.textContent='这个分类下暂无动态。';
      if(x)x.textContent='换个分类看看，或者回到全部动态。';
    }
  }
  var sc=document.getElementById('starCount');
  if(sc)sc.textContent=starSet.size?('（'+starSet.size+'）'):'';
  if(typeof updateStarCounts==='function')updateStarCounts();
}
var filterTimer=null;
function scheduleFilter(){
  if(filterTimer)clearTimeout(filterTimer);
  filterTimer=setTimeout(applyFilters,150);
}
function setCat(f){
  state.cat=f;state.star=(f==='starred');
  document.querySelectorAll('.tabs .chip').forEach(function(x){
    x.classList.toggle('on',x.getAttribute('data-filter')===f);
  });
  document.querySelectorAll('[data-filter="starred"]').forEach(function(x){
    x.classList.toggle('on',f==='starred');
  });
  moveThumb();applyFilters();
}
/* 分类 chips：用事件委托，动态加载的卡片里的分类 chip 也能点（B2） */
document.addEventListener('click',function(e){
  var b=e.target.closest('[data-filter]');
  if(!b)return;
  if(b.closest('#searchOverlay'))return; /* 浮层里的 chips 有自己的处理 */
  setCat(b.getAttribute('data-filter'));
});
/* 分段控件的白色滑块：量一下当前选中项的位置，滑动过去 */
var tabsEl=document.querySelector('.tabs');
var thumb=document.getElementById('tabsThumb');
function moveThumb(){
  if(!tabsEl||!thumb)return;
  var on=tabsEl.querySelector('.chip.on');
  if(!on){thumb.style.width='0px';return;}
  thumb.style.left=(on.offsetLeft)+'px';
  thumb.style.width=(on.offsetWidth)+'px';
}
window.addEventListener('resize',moveThumb);
window.addEventListener('load',moveThumb);
moveThumb();
/* 搜索：标题+摘要+来源即时过滤；“/” 聚焦；× 清空 */
var searchInput=document.getElementById('siteSearch');
if(searchInput){
  var box=searchInput.closest('.search');
  searchInput.addEventListener('input',function(){
    state.q=searchInput.value.trim().toLowerCase();
    if(box)box.classList.toggle('has-value',!!searchInput.value);
    scheduleFilter();
  });
  var clr=document.getElementById('searchClear');
  if(clr)clr.addEventListener('click',function(){searchInput.value='';state.q='';if(box)box.classList.remove('has-value');searchInput.focus();applyFilters();});
  document.addEventListener('keydown',function(e){
    if(e.key==='/'&&!(e.target instanceof HTMLInputElement||e.target instanceof HTMLTextAreaElement)){
      e.preventDefault();searchInput.focus();
    }
  });
}
/* 只看未读（桌面在首个日期行右侧，手机在单独一行） */
document.querySelectorAll('.unread-toggle').forEach(function(b){
  b.addEventListener('click',function(){
    state.unread=!state.unread;
    document.querySelectorAll('.unread-toggle').forEach(function(x){x.classList.toggle('on',state.unread);});
    applyFilters();
  });
});
/* 日期折叠：事件委托，动态加载的日期区也能折（B2） */
document.addEventListener('click',function(e){
  var b=e.target.closest('.dh-toggle');
  if(!b)return;
  var sec=b.closest('.day-sec');
  if(sec)sec.classList.toggle('collapsed');
});
/* 回到顶部 */
var toTop=document.getElementById('toTop');
if(toTop){
  toTop.addEventListener('click',function(){window.scrollTo({top:0,behavior:'smooth'});});
  window.addEventListener('scroll',function(){
    toTop.classList.toggle('show',window.scrollY>window.innerHeight*1.2);
  },{passive:true});
}
/* #starred 直达收藏视图（加载时与 hash 变化时都生效） */
if(location.hash==='#starred'){setCat('starred');}
window.addEventListener('hashchange',function(){
  if(location.hash==='#starred'){setCat('starred');}
});
/* 顶栏滚动阴影（A4）：滚出一点就加阴影 */
var topbar=document.querySelector('.topbar');
function syncTopbar(){if(topbar)topbar.classList.toggle('scrolled',window.scrollY>8);}
window.addEventListener('scroll',syncTopbar,{passive:true});syncTopbar();
/* 底栏点当前 tab：回顶；已在顶部则刷新（A5） */
document.querySelectorAll('.tabbar a').forEach(function(a){
  if(!a.classList.contains('on'))return;
  a.addEventListener('click',function(e){
    e.preventDefault();
    if(window.scrollY<10){location.reload();}
    else{window.scrollTo({top:0,behavior:'smooth'});}
  });
});
/* 收藏数量：侧栏/我的页/底栏都显示（B3/B4） */
function updateStarCounts(){
  document.querySelectorAll('[data-star-count]').forEach(function(el){el.textContent=starSet.size?('（'+starSet.size+'）'):(el.getAttribute('data-star-count-empty')||'');});
}
updateStarCounts();
/* 空状态操作按钮（B19）：清除筛选 / 去看精选（事件委托，搜索结果里的空状态也生效） */
document.addEventListener('click',function(e){
  var b=e.target.closest('[data-empty-action]');
  if(!b)return;
  var act=b.getAttribute('data-empty-action');
  state.q='';state.unread=false;
  var si=document.getElementById('siteSearch');
  if(si){si.value='';var bx=si.closest('.search');if(bx)bx.classList.remove('has-value');}
  var oi=document.getElementById('overlaySearch');
  if(oi)oi.value='';
  document.querySelectorAll('.unread-toggle').forEach(function(x){x.classList.remove('on');});
  setCat('all');
  if(act==='featured'){
    var f=document.getElementById('featured');
    if(f){f.scrollIntoView();}
    else{var br=document.querySelector('.topbar .brand')||document.querySelector('.sidebar .brand');if(br)location.href=br.getAttribute('href');}
  }
});
/* 手机搜索浮层（B14）：全屏层 + 最近搜索 + 分类 chips + 热议 */
var overlay=document.getElementById('searchOverlay');
var overlayInput=document.getElementById('overlaySearch');
function isMobile(){return window.matchMedia&&window.matchMedia('(max-width: 699px)').matches;}
function openOverlay(){
  if(!overlay)return;
  if(!isMobile()){var si=document.getElementById('siteSearch');if(si)si.focus();return;}
  overlay.hidden=false;document.body.style.overflow='hidden';
  renderRecent();
  if(overlayInput)setTimeout(function(){overlayInput.focus();},50);
}
function closeOverlay(){
  if(!overlay)return;
  overlay.hidden=true;document.body.style.overflow='';
}
document.querySelectorAll('.search-trigger').forEach(function(b){b.addEventListener('click',openOverlay);});
var ovClose=document.getElementById('overlayClose');
if(ovClose)ovClose.addEventListener('click',closeOverlay);
document.addEventListener('keydown',function(e){if(e.key==='Escape'&&overlay&&!overlay.hidden)closeOverlay();});
if(overlayInput){
  overlayInput.addEventListener('input',function(){
    state.q=overlayInput.value.trim().toLowerCase();
    var si=document.getElementById('siteSearch');if(si)si.value=overlayInput.value;
    scheduleFilter();
  });
  overlayInput.addEventListener('keydown',function(e){
    if(e.key==='Enter'){
      var q=overlayInput.value.trim();
      if(q)saveRecent(q);
      closeOverlay();
      var tl=document.getElementById('timeline');if(tl)tl.scrollIntoView();
    }
  });
}
function loadRecent(){try{return JSON.parse(localStorage.getItem(LS_RECENT)||'[]')||[];}catch(e){return [];}}
function saveRecent(q){
  var list=loadRecent().filter(function(x){return x!==q;});
  list.unshift(q);list=list.slice(0,8);
  try{localStorage.setItem(LS_RECENT,JSON.stringify(list));}catch(e){}
}
function renderRecent(){
  var box=document.getElementById('recentList');if(!box)return;
  var list=loadRecent();
  box.innerHTML=list.length?list.map(function(q){
    return '<div class="recent-row"><button type="button" class="chip" data-recent="'+q.replace(/"/g,'&quot;')+'">'+q.replace(/</g,'&lt;')+'</button></div>';
  }).join(''):'<p class="more-note">还没有搜索过。</p>';
  box.querySelectorAll('[data-recent]').forEach(function(b){
    b.addEventListener('click',function(){
      var q=b.getAttribute('data-recent');
      if(overlayInput)overlayInput.value=q;
      state.q=q.toLowerCase();
      var si=document.getElementById('siteSearch');if(si)si.value=q;
      applyFilters();closeOverlay();
      var tl=document.getElementById('timeline');if(tl)tl.scrollIntoView();
    });
  });
}
var clrRecent=document.getElementById('clearRecent');
if(clrRecent)clrRecent.addEventListener('click',function(){
  try{localStorage.removeItem(LS_RECENT);}catch(e){}renderRecent();
});
document.querySelectorAll('#searchOverlay [data-filter]').forEach(function(b){
  b.addEventListener('click',function(){setCat(b.getAttribute('data-filter'));closeOverlay();});
});
/* 我的页：收藏数量 + 更新日志红点（B4/B6） */
(function(){
  var dot=document.getElementById('changelogDot');
  if(dot){
    var latest=dot.getAttribute('data-changelog-version')||'';
    var read='';
    try{read=localStorage.getItem(LS_CL_READ)||'';}catch(e){}
    dot.hidden=!!(read&&read===latest);
  }
  var mc=document.getElementById('moreStarCount');
  if(mc)mc.textContent=starSet.size?String(starSet.size):'0';
})();
/* 更新日志页：打开即记为已读（B6） */
(function(){
  var pg=document.getElementById('changelogPage');
  if(pg){
    var v=pg.getAttribute('data-changelog-version')||'';
    if(v){try{localStorage.setItem(LS_CL_READ,v);}catch(e){}}
  }
})();
/* ============ 客户端数据层：按天分块（data/days/） ============ */
/* 首页首屏由服务端渲染；浏览器只在需要时才按天取分块：分页一次取一天，
   搜索与收藏页在用户操作时才并行取全部天（仍按天分块，不再拉 30 天单文件）。 */
var dayIndexPromise=null;
var dayCache={};
function getDayIndex(){
  if(dayIndexPromise)return dayIndexPromise;
  dayIndexPromise=fetch('data/days/index.json').then(function(r){
    if(!r.ok)throw new Error('HTTP '+r.status);return r.json();
  }).then(function(d){
    return (d.days||[]).map(function(x){return x.date;});
  }).catch(function(e){dayIndexPromise=null;throw e;});
  return dayIndexPromise;
}
function getDay(date){
  if(dayCache[date])return dayCache[date];
  dayCache[date]=fetch('data/days/'+date+'.json').then(function(r){
    if(!r.ok)throw new Error('HTTP '+r.status);return r.json();
  }).then(function(d){
    return (d.items||[]).sort(function(a,b){return new Date(b.published)-new Date(a.published);});
  }).catch(function(e){delete dayCache[date];throw e;});
  return dayCache[date];
}
/* 全量：只在搜索 / 收藏页按需调用（并行取各天分块并缓存），首页加载时不调用 */
function getStore(){
  return getDayIndex().then(function(days){
    return Promise.all(days.map(getDay));
  }).then(function(lists){
    var all=[];
    lists.forEach(function(l){all=all.concat(l);});
    return all.sort(function(a,b){return new Date(b.published)-new Date(a.published);});
  });
}
/* 收藏页：从本地快照渲染，查 data/days/ 分块判断是否下架（B3） */
(function(){
  var list=document.getElementById('starList');
  if(!list)return;
  var empty=document.getElementById('starEmpty');
  var ids=Array.from(starSet);
  if(!ids.length){if(empty)empty.hidden=false;return;}
  getStore().then(function(items){
    var live={};
    items.forEach(function(it){live[it.id]=it;});
    var html=ids.map(function(id){
      var m=starMeta[id]||{};
      var it=live[id];
      var gone=!it;
      var title=m.title||(it?(it.zh_title||it.title):'（标题未知）');
      var link=m.link||(it?it.link:'#');
      var source=m.source||(it?it.source:'');
      var at=m.at?new Date(m.at):null;
      var atStr=at?('收藏于 '+at.getFullYear()+'年'+(at.getMonth()+1)+'月'+at.getDate()+'日'):'';
      return '<article class="feed-item starred-item'+(gone?' is-gone':'')+'">'
        +'<header class="fi-head"><span class="src">'+source.replace(/</g,'&lt;')+'</span>'
        +(gone?'<span class="gone-tag">已下架</span>':'')
        +'<span class="sp"><button type="button" class="star-btn on" data-unstar="'+id+'" aria-label="取消收藏" title="取消收藏">'
        +'<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>'
        +'</button></span></header>'
        +'<h3><a href="items/'+id+'.html">'+title.replace(/</g,'&lt;')+'</a></h3>'
        +(gone?'<p class="sum">这条动态已不在本站 30 天数据里（可能已下架或超出保存期），只保留了你收藏时的标题与链接。</p>':'')
        +(atStr?'<p class="starred-at">'+atStr+'</p>':'')
        +'</article>';
    }).join('');
    list.innerHTML=html;
    list.querySelectorAll('[data-unstar]').forEach(function(b){
      b.addEventListener('click',function(){
        var id=b.getAttribute('data-unstar');
        starSet.delete(id);delete starMeta[id];
        saveSet(LS_STAR,starSet);saveObj(LS_STAR_META,starMeta);
        updateStarCounts();
        b.closest('.starred-item').remove();
        if(!list.querySelector('.starred-item')&&empty)empty.hidden=false;
      });
    });
  }).catch(function(){
    if(empty)empty.hidden=false;
  });
})();
/* ============ B2 分页 + B17 全量搜索 + B18 滚动恢复 ============ */
function escHtml(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}
var SEARCH_ICON_SVG='<svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>';
var BOOKMARK_SVG='<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>';
var CHEV_SVG='<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>';
var IH_CFG=null;
try{var cfgEl=document.getElementById('ihConfig');if(cfgEl)IH_CFG=JSON.parse(cfgEl.textContent);}catch(e){IH_CFG=null;}
/* getStore() 见上方的客户端数据层（按天分块取 data/days/）。 */
/* 北京时间的年月日时分（用 UTC+8 换算，不依赖浏览器时区） */
function cstParts(date){
  var c=new Date(date.getTime()+8*3600000);
  var p=function(n){return String(n).padStart(2,'0');};
  return {y:c.getUTCFullYear(),m:c.getUTCMonth()+1,d:c.getUTCDate(),
    hh:c.getUTCHours(),mm:c.getUTCMinutes(),wd:c.getUTCDay(),
    iso:c.getUTCFullYear()+'-'+p(c.getUTCMonth()+1)+'-'+p(c.getUTCDate()),
    hm:p(c.getUTCHours())+':'+p(c.getUTCMinutes())};
}
function todayCST(){return cstParts(new Date()).iso;}
function fmtCST(iso){
  var p=cstParts(new Date(iso));
  return p.m+'月'+p.d+'日 '+p.hm;
}
/* 与 Python score()/reason_for() 同规则的客户端版（动态卡片用） */
function computeMeta(it){
  var tier=it.tier||(IH_CFG?IH_CFG.tiers[it.source_id]:null)||'T2';
  var labels=it.tags||[];
  var score=0,reason='';
  if(IH_CFG){
    var pub=new Date(it.published);
    var ageH=(Date.now()-pub.getTime())/3600000;
    score=IH_CFG.base;
    for(var i=0;i<IH_CFG.recency.length;i++){
      var r=IH_CFG.recency[i];
      if(ageH<=r.max_hours){score+=r.bonus;break;}
    }
    score+=((IH_CFG.tierBonus||{})[tier]||0);
    var text=((it.title||'')+' '+(it.zh_oneliner||'')).toLowerCase();
    var devHits=0;
    Object.keys(IH_CFG.devLabels||{}).forEach(function(kw){
      if(text.indexOf(kw.toLowerCase())>-1)devHits++;
    });
    score+=Math.min(devHits*IH_CFG.devBonus,IH_CFG.devCap);
    var noiseHits=0;
    (IH_CFG.noiseKw||[]).forEach(function(kw){
      if(text.indexOf(kw.toLowerCase())>-1)noiseHits++;
    });
    score+=Math.max(noiseHits*IH_CFG.noisePenalty,IH_CFG.noiseFloor);
    score=Math.max(0,Math.min(100,score));
    if(!labels.length){
      var seen={};
      Object.keys(IH_CFG.devLabels||{}).forEach(function(kw){
        if(text.indexOf(kw.toLowerCase())>-1){
          var lab=IH_CFG.devLabels[kw];
          if(!seen[lab]){seen[lab]=1;labels.push(lab);}
        }
      });
      labels=labels.slice(0,3);
    }
    var parts=[];
    if(tier==='T1')parts.push('官方来源');
    if(labels.length)parts.push('涉及'+labels.slice(0,2).join('与'));
    if(ageH<=6)parts.push('6 小时内发布');else if(ageH<=24)parts.push('24 小时内发布');
    if(parts.length<2)parts.push('与本主题相关');
    reason=parts.join(' · ');
  }else{
    score=it.score||0;reason=it.reason||'';
  }
  return {score:score,reason:reason,labels:labels,tier:tier};
}
function cardHTML(it){
  var m=computeMeta(it);
  var title=it.zh_title||it.title;
  var summary=it.zh_oneliner||'';
  var en=it.en_title||it.title;
  var pub=cstParts(new Date(it.published));
  var off=m.tier==='T1'?'<span class="off-tag">官方</span>':'';
  var isNew=false;
  if(it.fetched_at){
    isNew=cstParts(new Date(it.fetched_at)).iso===todayCST()
      &&(Date.now()-new Date(it.published).getTime())<=86400000;
  }
  var newHtml=isNew?'<span class="new-pill">新</span>':'';
  var tagsHtml=m.labels.length?'<div class="fi-tags">'+m.labels.map(function(t){
    return '<a class="tag" href="topics/'+((IH_CFG&&IH_CFG.tagSlugs[t])||t)+'.html">#'+escHtml(t)+'</a>';
  }).join('')+'</div>':'';
  var scoreCls=m.score>=85?'t-hot':(m.score>=70?'t-acc':'t-quiet');
  return '<article class="feed-item" data-id="'+escHtml(it.id)+'" data-category="'+escHtml(it.category||'')+'"'
    +' data-official="'+(m.tier==='T1'?'1':'0')+'" data-en="'+escHtml(en)+'">'
    +'<header class="fi-head"><span class="src">'+escHtml(it.source)+'</span>'+off
    +'<time class="pt">· '+pub.hm+'</time>'+newHtml
    +'<span class="sp"><span class="score-pill '+scoreCls+'" title="评分 '+m.score+'/100">'
    +'<span class="lbl">评分</span><span class="sep"></span><span class="num">'+m.score+'</span></span>'
    +'<button type="button" class="star-btn" aria-label="收藏" title="收藏">'+BOOKMARK_SVG+'</button></span></header>'
    +'<h3><a href="items/'+escHtml(it.id)+'.html">'+escHtml(title)+'</a></h3>'
    +(summary?'<p class="sum">'+escHtml(summary)+'</p>':'')
    +'<div class="fi-foot"><button type="button" class="chip cat" data-filter="'+escHtml(it.category||'')+'">'
    +escHtml(it.category_label||it.category||'')+'</button>'
    +'<span class="when">'+escHtml(fmtCST(it.published))+'</span></div>'
    +tagsHtml
    +'<p class="fi-reason">推荐理由：'+escHtml(m.reason)+'</p>'
    +'</article>';
}
function slotHTML(it){
  var pub=cstParts(new Date(it.published));
  return '<li class="slot" data-category="'+escHtml(it.category||'')+'">'
    +'<time class="slot-time" datetime="'+escHtml(it.published)+'">'+pub.hm+'</time>'
    +'<span class="rail" aria-hidden="true"></span>'
    +cardHTML(it)+'</li>';
}
function normTitle(t){
  return (t||'').toLowerCase().replace(/[\\s\\-_·•|/\\:;,.!?？！。、，；：（）()\\[\\]{}“”"'‘’<>《》]+/g,'');
}
function groupSimilarJS(items){
  var groups=[];
  items.forEach(function(it){
    var norm=normTitle(it.zh_title||it.title);
    var date=cstParts(new Date(it.published)).iso;
    var merged=false;
    if(norm.length>=10){
      for(var i=0;i<groups.length;i++){
        var g=groups[i],m=g.main;
        if(m.source_id!==it.source_id||cstParts(new Date(m.published)).iso!==date)continue;
        var mn=normTitle(m.zh_title||m.title);
        if(mn.length<10)continue;
        if(norm===mn||((norm.indexOf(mn)===0||mn.indexOf(norm)===0)
            &&Math.min(norm.length,mn.length)/Math.max(norm.length,mn.length)>=0.8)){
          g.extra.push(it);merged=true;break;
        }
      }
    }
    if(!merged)groups.push({main:it,extra:[]});
  });
  return groups;
}
function groupSlotHTML(g){
  var slot=slotHTML(g.main);
  if(!g.extra.length)return slot;
  var rows=g.extra.map(function(e){
    var p=cstParts(new Date(e.published));
    return '<li><a href="items/'+escHtml(e.id)+'.html">'+escHtml(e.zh_title||e.title)+'</a>'
      +'<span class="ge-time">'+p.hm+'</span></li>';
  }).join('');
  var toggle='<button type="button" class="group-toggle" aria-expanded="false">另有 '+g.extra.length+' 篇报道 <span aria-hidden="true">▾</span></button>';
  var extra='<div class="group-extra" hidden><ul class="group-extra-list">'+rows+'</ul></div>';
  return slot.slice(0,-5)+toggle+extra+'</li>';
}
function dayHeaderHTML(dateISO,count){
  var parts=dateISO.split('-');
  var wd=new Date(+parts[0],+parts[1]-1,+parts[2]).getDay();
  var isToday=dateISO===todayCST();
  var name=isToday?'今天':(+parts[1]+'月'+(+parts[2])+'日');
  var wdShort=['周日','周一','周二','周三','周四','周五','周六'][wd];
  var wdFull=['星期日','星期一','星期二','星期三','星期四','星期五','星期六'][wd];
  return '<header class="day-head'+(isToday?' is-today':'')+'">'
    +'<span class="dh-name">'+name+'</span>'
    +'<span class="dh-date">'+(+parts[1])+'月'+(+parts[2])+'日</span>'
    +'<button type="button" class="dh-toggle" aria-label="收起/展开这一天">'+CHEV_SVG+'</button>'
    +'<span class="dh-wd dh-wd-short">'+wdShort+'</span>'
    +'<span class="dh-wd dh-wd-full">'+wdFull+'</span>'
    +'<span class="dh-count"><b class="num">'+count+'</b> 条</span></header>';
}
function renderBatch(items){
  var groups=groupSimilarJS(items);
  var days={},order=[];
  groups.forEach(function(g){
    var d=cstParts(new Date(g.main.published)).iso;
    if(!days[d]){days[d]=[];order.push(d);}
    days[d].push(g);
  });
  var tl=document.getElementById('timeline');
  if(!tl)return;
  order.forEach(function(d){
    var html=days[d].map(groupSlotHTML).join('');
    var count=days[d].reduce(function(n,g){return n+1+g.extra.length;},0);
    var sec=tl.querySelector('.day-sec[data-date="'+d+'"]');
    if(sec){
      var ol=sec.querySelector('.day-list');
      if(ol)ol.insertAdjacentHTML('beforeend',html);
      var cnt=sec.querySelector('.dh-count .num');
      if(cnt)cnt.textContent=parseInt(cnt.textContent||'0',10)+count;
    }else{
      tl.insertAdjacentHTML('beforeend',
        '<section class="day-sec" data-date="'+d+'">'+dayHeaderHTML(d,count)
        +'<ol class="day-list">'+html+'</ol></section>');
    }
  });
  tl.querySelectorAll('.feed-item').forEach(bindFeedItem);
  applyFilters();
}
/* 分页状态机：加载态 / 失败重试 / 到底 */
var lmState={loading:false,done:false};
function setLoadMoreState(s){
  var btn=document.getElementById('loadMoreBtn'),st=document.getElementById('loadMoreState'),
      wrap=document.getElementById('loadMoreWrap'),end=document.getElementById('feedEnd');
  if(!btn)return;
  if(s==='loading'){btn.disabled=true;btn.innerHTML='<span class="spin"></span>正在加载';if(st)st.textContent='';}
  else if(s==='error'){btn.disabled=false;btn.textContent='加载失败，点击重试';if(st)st.textContent='网络或数据有问题，点按钮再试一次。';}
  else if(s==='done'){if(wrap)wrap.hidden=true;if(end)end.hidden=false;}
  else{btn.disabled=false;btn.textContent='加载更多';if(st)st.textContent='';}
}
/* 分页：按天取分块，一天不够再取下一天，直到凑满 30 条未见过的卡片 */
var lmDayIdx=0,lmBuffer=[];
function loadMore(){
  if(lmState.loading||lmState.done||state.q)return Promise.resolve(false);
  var tl=document.getElementById('timeline');
  if(!tl)return Promise.resolve(false);
  lmState.loading=true;setLoadMoreState('loading');
  var seen={};
  tl.querySelectorAll('.feed-item').forEach(function(el){seen[el.getAttribute('data-id')]=1;});
  tl.querySelectorAll('.group-extra-list a').forEach(function(a){
    var m=/items\\/([0-9a-f]+)\\.html/.exec(a.getAttribute('href')||'');
    if(m)seen[m[1]]=1;
  });
  return getDayIndex().then(function(days){
    var next=[];
    function fill(){
      while(next.length<30&&lmBuffer.length){
        var it=lmBuffer.shift();
        if(!seen[it.id])next.push(it);
      }
      if(next.length>=30||lmDayIdx>=days.length)return Promise.resolve(next);
      var d=days[lmDayIdx++];
      return getDay(d).then(function(items){lmBuffer=items.slice();return fill();});
    }
    return fill();
  }).then(function(next){
    if(!next.length){lmState.done=true;lmState.loading=false;setLoadMoreState('done');saveScrollState();return false;}
    renderBatch(next);
    lmState.loading=false;
    if(next.length<30){lmState.done=true;setLoadMoreState('done');}
    else setLoadMoreState('idle');
    saveScrollState();
    return true;
  }).catch(function(){
    lmState.loading=false;setLoadMoreState('error');
    return false;
  });
}
var loadBtn=document.getElementById('loadMoreBtn');
if(loadBtn)loadBtn.addEventListener('click',function(){loadMore();});
var sentinel=document.getElementById('loadMoreSentinel');
if(sentinel&&'IntersectionObserver' in window){
  var io=new IntersectionObserver(function(entries){
    entries.forEach(function(en){if(en.isIntersecting)loadMore();});
  },{rootMargin:'900px 0px'});
  io.observe(sentinel);
}
/* 全量搜索模式（B2/B17）：标题 > 摘要 > 来源，同级按时间倒序 */
var searchMode=false;
function enterSearchMode(){
  var sr=document.getElementById('searchResults');
  if(!sr)return;
  searchMode=true;
  ['featured','hot','timeline','loadMoreWrap','loadMoreSentinel','feedEnd','noResult'].forEach(function(id){
    var el=document.getElementById(id);if(el)el.hidden=true;
  });
  sr.hidden=false;
  renderSearchResults();
}
function exitSearchMode(){
  if(!searchMode)return;
  searchMode=false;
  ['featured','hot','timeline','loadMoreSentinel'].forEach(function(id){
    var el=document.getElementById(id);if(el)el.hidden=false;
  });
  var wrap=document.getElementById('loadMoreWrap');if(wrap)wrap.hidden=lmState.done;
  var end=document.getElementById('feedEnd');if(end)end.hidden=!lmState.done;
  var sr=document.getElementById('searchResults');if(sr)sr.hidden=true;
}
function matchFiltersData(it){
  if(state.cat==='official'&&(it.tier||(IH_CFG?IH_CFG.tiers[it.source_id]:'T2'))!=='T1')return false;
  if(state.cat==='starred'&&!starSet.has(it.id))return false;
  if(state.cat!=='all'&&state.cat!=='starred'&&state.cat!=='official'&&it.category!==state.cat)return false;
  if(state.unread&&readSet.has(it.id))return false;
  return true;
}
function renderSearchResults(){
  var srList=document.getElementById('srList'),srCount=document.getElementById('srCount');
  if(!srList)return;
  var q=state.q;
  srList.innerHTML='<p class="more-note">正在搜索…</p>';
  getStore().then(function(items){
    if(state.q!==q)return;
    var scored=[];
    items.forEach(function(it){
      if(!matchFiltersData(it))return;
      var title=((it.zh_title||it.title||'')+'').toLowerCase();
      var sum=((it.zh_oneliner||'')+'').toLowerCase();
      var src=(it.source||'').toLowerCase();
      var tier=0;
      if(title.indexOf(q)>-1)tier=3;
      else if(sum.indexOf(q)>-1)tier=2;
      else if(src.indexOf(q)>-1)tier=1;
      if(tier)scored.push({it:it,tier:tier});
    });
    scored.sort(function(a,b){
      return b.tier-a.tier||(new Date(b.it.published)-new Date(a.it.published));
    });
    if(srCount)srCount.textContent='找到 '+scored.length+' 条';
    if(!scored.length){
      srList.innerHTML='<div class="empty-state"><div class="empty-icon">'+SEARCH_ICON_SVG+'</div>'
        +'<h3 class="empty-title">没有匹配「'+escHtml(state.q)+'」的动态。</h3>'
        +'<p class="empty-text">换个关键词试试，或者清除搜索看看全部。</p>'
        +'<div class="empty-actions"><button type="button" class="empty-btn" data-empty-action="clear">清除筛选</button>'
        +'<button type="button" class="empty-btn primary" data-empty-action="featured">去看精选</button></div></div>';
      return;
    }
    var show=scored.slice(0,50);
    srList.innerHTML=show.map(function(s){return cardHTML(s.it);}).join('')
      +(scored.length>50?'<p class="more-note">只显示前 50 条，共 '+scored.length+' 条。</p>':'');
    srList.querySelectorAll('.feed-item').forEach(bindFeedItem);
  }).catch(function(){
    srList.innerHTML='<div class="empty-state"><h3 class="empty-title">搜索暂时不可用</h3>'
      +'<p class="empty-text">数据没加载出来，刷新页面再试。</p></div>';
  });
}
/* 滚动恢复（B18）：从详情页/热点页返回首页时恢复滚动位置与已加载批次数 */
var SCROLL_KEY='__SLUG__-scroll';
function saveScrollState(){
  var tl=document.getElementById('timeline');
  if(!tl)return;
  try{sessionStorage.setItem(SCROLL_KEY,JSON.stringify({
    y:window.scrollY,n:tl.querySelectorAll('.feed-item').length,t:Date.now()}));}catch(e){}
}
window.addEventListener('pagehide',saveScrollState);
var scrollSaveTimer=null;
window.addEventListener('scroll',function(){
  if(scrollSaveTimer)return;
  scrollSaveTimer=setTimeout(function(){scrollSaveTimer=null;saveScrollState();},500);
},{passive:true});
function maybeRestoreScroll(){
  var tl=document.getElementById('timeline');
  if(!tl)return;
  var nav=performance.getEntriesByType&&performance.getEntriesByType('navigation')[0];
  var isBack=nav&&nav.type==='back_forward';
  var sameRef=document.referrer&&document.referrer.indexOf(location.host)>-1;
  if(!isBack&&!sameRef)return;
  var raw=null;try{raw=sessionStorage.getItem(SCROLL_KEY);}catch(e){}
  if(!raw)return;
  var st=null;try{st=JSON.parse(raw);}catch(e){}
  if(!st||!st.n||st.n<=100||Date.now()-st.t>1800000)return;
  var target=st.n;
  (function again(ok){
    var cur=tl.querySelectorAll('.feed-item').length;
    if(ok&&cur<target){loadMore().then(again);return;}
    window.scrollTo(0,st.y);
  })(true);
}
maybeRestoreScroll();
/* 同事件归组展开（B13）：事件委托，动态加载的也生效 */
document.addEventListener('click',function(e){
  var t=e.target.closest('.group-toggle');
  if(!t)return;
  var li=t.closest('.slot');
  var extra=li?li.querySelector('.group-extra'):null;
  if(!extra)return;
  var open=extra.hidden;
  extra.hidden=!open;
  t.setAttribute('aria-expanded',open?'true':'false');
  var n=extra.querySelectorAll('li').length;
  t.innerHTML=open?'收起 <span aria-hidden="true">▴</span>':'另有 '+n+' 篇报道 <span aria-hidden="true">▾</span>';
});
/* 浮层搜索框的清空按钮（B14） */
var ovClear=document.getElementById('overlaySearchClear');
if(ovClear)ovClear.addEventListener('click',function(){
  if(overlayInput){overlayInput.value='';overlayInput.dispatchEvent(new Event('input'));overlayInput.focus();}
});
/* 详情页（B20）：打开即记已读；收藏；返回；复制链接；分享 */
(function(){
  var pg=document.querySelector('[data-item-id]');
  if(!pg)return;
  var id=pg.getAttribute('data-item-id');
  if(id&&!readSet.has(id)){readSet.add(id);saveSet(LS_READ,readSet);}
  var star=document.getElementById('itemStarBtn');
  if(star&&id){
    var syncStar=function(){
      var on=starSet.has(id);
      star.classList.toggle('on',on);
      var sp=star.querySelector('span');if(sp)sp.textContent=on?'已收藏':'收藏';
      star.setAttribute('aria-label',on?'取消收藏':'收藏');star.title=on?'取消收藏':'收藏';
    };
    syncStar();
    star.addEventListener('click',function(){
      if(starSet.has(id)){starSet.delete(id);delete starMeta[id];}
      else{
        starSet.add(id);
        starMeta[id]={title:star.getAttribute('data-title')||'',
          link:star.getAttribute('data-link')||'',
          source:star.getAttribute('data-source')||'',at:new Date().toISOString()};
      }
      saveSet(LS_STAR,starSet);saveObj(LS_STAR_META,starMeta);
      syncStar();updateStarCounts();
    });
  }
  var back=document.getElementById('backBtn');
  if(back)back.addEventListener('click',function(){
    if(document.referrer&&document.referrer.indexOf(location.host)>-1){history.back();}
    else{location.href=back.getAttribute('data-home')||'../index.html';}
  });
  var copy=document.getElementById('copyLinkBtn');
  function fallbackCopy(text){
    var ta=document.createElement('textarea');ta.value=text;
    ta.style.position='fixed';ta.style.opacity='0';
    document.body.appendChild(ta);ta.select();
    try{document.execCommand('copy');}catch(e){}
    document.body.removeChild(ta);
  }
  if(copy)copy.addEventListener('click',function(){
    var url=location.href;
    var done=function(){copy.textContent='已复制';setTimeout(function(){copy.textContent='复制链接';},1500);};
    if(navigator.clipboard&&navigator.clipboard.writeText){
      navigator.clipboard.writeText(url).then(done).catch(function(){fallbackCopy(url);done();});
    }else{fallbackCopy(url);done();}
  });
  var share=document.getElementById('shareBtn');
  if(share&&navigator.share){
    share.hidden=false;
    share.addEventListener('click',function(){
      navigator.share({title:document.title,url:location.href}).catch(function(){});
    });
  }
})();
})();
</script>
"""

# 外置 JS 文件内容：去掉 SCRIPT 首尾的 <script> 标签
# （行内主题启动脚本 THEME_BOOT 不受影响，继续内联在 <head> 里）
_SCRIPT_JS = SCRIPT.strip()
assert _SCRIPT_JS.startswith("<script>") and _SCRIPT_JS.endswith("</script>")
SCRIPT_JS = _SCRIPT_JS[len("<script>"):-len("</script>")].strip() + "\n"

# 英文版 JS：对 SCRIPT 做字符串级翻译（字段名 zh_* -> en_* + 界面文案英译）。
# 中文版 SCRIPT_JS 一字不动；英文版只在 en/ 树里用。JS 注释里的中文不翻译（不可见）。
_JS_EN_REPLACEMENTS = [
    # 字段名（最先替换；只出现在代码里，不在注释里）
    ("zh_title", "en_title"),
    ("zh_oneliner", "en_oneliner"),
    ("('（'+starSet.size+'）')", "('('+starSet.size+')')"),
    ("b.setAttribute('aria-label','外观：'+(mode==='dark'?'深色':mode==='light'?'浅色':'跟随系统')+'（点击切换）');",
     "b.setAttribute('aria-label','Appearance: '+(mode==='dark'?'dark':mode==='light'?'light':'system')+' (click to switch)');"),
    ("star.setAttribute('aria-label','取消收藏');star.title='取消收藏';",
     "star.setAttribute('aria-label','Unsave');star.title='Unsave';"),
    ("star.classList.remove('on');star.setAttribute('aria-label','收藏');star.title='收藏';",
     "star.classList.remove('on');star.setAttribute('aria-label','Save');star.title='Save';"),
    ("if(t)t.textContent='还没有收藏';",
     "if(t)t.textContent='No saved items yet.';"),
    ("if(x)x.textContent='去点卡片右上角的书签，喜欢的动态就会出现在这里。';",
     "if(x)x.textContent='Tap the bookmark on a card and the items you like will show up here.';"),
    ("if(t)t.textContent='这批都读过了';",
     "if(t)t.textContent='All caught up';"),
    ("if(x)x.textContent='关掉「只看未读」可以看到全部动态。';",
     "if(x)x.textContent='Turn off \"Unread only\" to see everything.';"),
    ("if(t)t.textContent='没有匹配「'+state.q+'」的动态。';",
     "if(t)t.textContent='No items matching \"'+state.q+'\".';"),
    ("if(x)x.textContent='换个关键词试试，或者清除搜索看看全部。';",
     "if(x)x.textContent='Try another keyword, or clear the search to see everything.';"),
    ("if(t)t.textContent='这个分类下暂无动态。';",
     "if(t)t.textContent='No items in this category yet.';"),
    ("if(x)x.textContent='换个分类看看，或者回到全部动态。';",
     "if(x)x.textContent='Try another category, or go back to all items.';"),
    ("'<p class=\"more-note\">还没有搜索过。</p>'",
     "'<p class=\"more-note\">No searches yet.</p>'"),
    ("var title=m.title||(it?(it.en_title||it.title):'（标题未知）');",
     "var title=m.title||(it?(it.en_title||it.title):'(Unknown title)');"),
    ("var atStr=at?('收藏于 '+at.getFullYear()+'年'+(at.getMonth()+1)+'月'+at.getDate()+'日'):'';",
     "var atStr=at?('Saved on '+['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][at.getMonth()]+' '+at.getDate()+', '+at.getFullYear()):'';"),
    ("'<span class=\"gone-tag\">已下架</span>'",
     "'<span class=\"gone-tag\">Removed</span>'"),
    ('aria-label="取消收藏" title="取消收藏"',
     'aria-label="Unsave" title="Unsave"'),
    ("'<p class=\"sum\">这条动态已不在本站 30 天数据里（可能已下架或超出保存期），只保留了你收藏时的标题与链接。</p>'",
     "'<p class=\"sum\">This item is no longer in the 30-day data on this site (it may have been removed or aged out). Only the title and link from when you saved it are kept.</p>'"),
    ("return p.m+'月'+p.d+'日 '+p.hm;",
     "return ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][p.m-1]+' '+p.d+', '+p.hm;"),
    ("if(tier==='T1')parts.push('官方来源');",
     "if(tier==='T1')parts.push('Official source');"),
    ("if(labels.length)parts.push('涉及'+labels.slice(0,2).join('与'));",
     "if(labels.length)parts.push('Covers '+labels.slice(0,2).join(' and '));"),
    ("if(ageH<=6)parts.push('6 小时内发布');else if(ageH<=24)parts.push('24 小时内发布');",
     "if(ageH<=6)parts.push('Published within 6 hours');else if(ageH<=24)parts.push('Published within 24 hours');"),
    ("if(parts.length<2)parts.push('与本主题相关');",
     "if(parts.length<2)parts.push('Relevant to this topic');"),
    ("'<span class=\"off-tag\">官方</span>'",
     "'<span class=\"off-tag\">Official</span>'"),
    ("'<span class=\"new-pill\">新</span>'",
     "'<span class=\"new-pill\">New</span>'"),
    ("title=\"评分 '+m.score+'/100\"",
     "title=\"Score '+m.score+'/100\""),
    ("'<span class=\"lbl\">评分</span>",
     "'<span class=\"lbl\">Score</span>"),
    ('class="star-btn" aria-label="收藏" title="收藏"',
     'class="star-btn" aria-label="Save" title="Save"'),
    ("'<p class=\"fi-reason\">推荐理由：'",
     "'<p class=\"fi-reason\">Why this: '"),
    ("var toggle='<button type=\"button\" class=\"group-toggle\" aria-expanded=\"false\">另有 '+g.extra.length+' 篇报道 <span aria-hidden=\"true\">▾</span></button>';",
     "var toggle='<button type=\"button\" class=\"group-toggle\" aria-expanded=\"false\">'+g.extra.length+' more reports <span aria-hidden=\"true\">▾</span></button>';"),
    ("var name=isToday?'今天':(+parts[1]+'月'+(+parts[2])+'日');",
     "var name=isToday?'Today':(['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][+parts[1]-1]+' '+(+parts[2]));"),
    ("var wdShort=['周日','周一','周二','周三','周四','周五','周六'][wd];",
     "var wdShort=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'][wd];"),
    ("var wdFull=['星期日','星期一','星期二','星期三','星期四','星期五','星期六'][wd];",
     "var wdFull=['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'][wd];"),
    ("+'<span class=\"dh-date\">'+(+parts[1])+'月'+(+parts[2])+'日</span>'",
     "+'<span class=\"dh-date\">'+(['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][+parts[1]-1]+' '+(+parts[2]))+'</span>'"),
    ('aria-label="收起/展开这一天"',
     'aria-label="Collapse/expand this day"'),
    ("+'<span class=\"dh-count\"><b class=\"num\">'+count+'</b> 条</span></header>';",
     "+'<span class=\"dh-count\"><b class=\"num\">'+count+'</b> items</span></header>';"),
    ("btn.innerHTML='<span class=\"spin\"></span>正在加载';",
     "btn.innerHTML='<span class=\"spin\"></span>Loading';"),
    ("btn.textContent='加载失败，点击重试';if(st)st.textContent='网络或数据有问题，点按钮再试一次。';",
     "btn.textContent='Failed to load, click to retry';if(st)st.textContent='Something is wrong with the network or data. Click the button to try again.';"),
    ("btn.textContent='加载更多';",
     "btn.textContent='Load more';"),
    ("srList.innerHTML='<p class=\"more-note\">正在搜索…</p>';",
     "srList.innerHTML='<p class=\"more-note\">Searching…</p>';"),
    ("srCount.textContent='找到 '+scored.length+' 条';",
     "srCount.textContent='Found '+scored.length+' items';"),
    ("'<h3 class=\"empty-title\">没有匹配「'+escHtml(state.q)+'」的动态。</h3>'",
     "'<h3 class=\"empty-title\">No items matching \"'+escHtml(state.q)+'\".</h3>'"),
    ("'<p class=\"empty-text\">换个关键词试试，或者清除搜索看看全部。</p>'",
     "'<p class=\"empty-text\">Try another keyword, or clear the search to see everything.</p>'"),
    ("<button type=\"button\" class=\"empty-btn\" data-empty-action=\"clear\">清除筛选</button>",
     "<button type=\"button\" class=\"empty-btn\" data-empty-action=\"clear\">Clear filters</button>"),
    ("'<button type=\"button\" class=\"empty-btn primary\" data-empty-action=\"featured\">去看精选</button></div></div>';",
     "'<button type=\"button\" class=\"empty-btn primary\" data-empty-action=\"featured\">See featured</button></div></div>';"),
    ("'<p class=\"more-note\">只显示前 50 条，共 '+scored.length+' 条。</p>'",
     "'<p class=\"more-note\">Showing the first 50 of '+scored.length+' items.</p>'"),
    ("<h3 class=\"empty-title\">搜索暂时不可用</h3>",
     "<h3 class=\"empty-title\">Search is unavailable right now</h3>"),
    ("'<p class=\"empty-text\">数据没加载出来，刷新页面再试。</p></div>';",
     "'<p class=\"empty-text\">The data did not load. Refresh the page and try again.</p></div>';"),
    ("t.innerHTML=open?'收起 <span aria-hidden=\"true\">▴</span>':'另有 '+n+' 篇报道 <span aria-hidden=\"true\">▾</span>';",
     "t.innerHTML=open?'Collapse <span aria-hidden=\"true\">▴</span>':n+' more reports <span aria-hidden=\"true\">▾</span>';"),
    ("if(sp)sp.textContent=on?'已收藏':'收藏';",
     "if(sp)sp.textContent=on?'Saved':'Save';"),
    ("star.setAttribute('aria-label',on?'取消收藏':'收藏');star.title=on?'取消收藏':'收藏';",
     "star.setAttribute('aria-label',on?'Unsave':'Save');star.title=on?'Unsave':'Save';"),
    ("var done=function(){copy.textContent='已复制';setTimeout(function(){copy.textContent='复制链接';},1500);};",
     "var done=function(){copy.textContent='Copied';setTimeout(function(){copy.textContent='Copy link';},1500);};"),
]


def _build_script_en(script):
    out = script
    for old, new in _JS_EN_REPLACEMENTS:
        if old not in out:
            raise AssertionError("JS EN replacement source missing: %r" % old[:60])
        out = out.replace(old, new)
    return out


SCRIPT_EN = _build_script_en(SCRIPT)
_SCRIPT_EN_JS = SCRIPT_EN.strip()
assert _SCRIPT_EN_JS.startswith("<script>") and _SCRIPT_EN_JS.endswith("</script>")
SCRIPT_JS_EN = _SCRIPT_EN_JS[len("<script>"):-len("</script>")].strip() + "\n"


def _storage_prefix(site):
    """localStorage 键前缀：取 site.slug，各站互不干扰。"""
    return site.get("slug", "hot")


def theme_boot(site):
    return THEME_BOOT.replace("__SLUG__-", _storage_prefix(site) + "-")


def script_js(site):
    return SCRIPT_JS.replace("__SLUG__-", _storage_prefix(site) + "-")


def script_js_en(site):
    return SCRIPT_JS_EN.replace("__SLUG__-", _storage_prefix(site) + "-")


def _logo(size):
    return LOGO_SVG.replace('width="44" height="44"',
                            f'width="{size}" height="{size}"')


def _tree_url(site_url, rel_path, lang):
    """某语言树内某相对路径的绝对 URL（rel_path='' 为树首页）。"""
    if lang == "en":
        return site_url + "/en/" + rel_path
    return site_url + "/" + rel_path


def _alt_lang_href(lang, rel_path):
    """到另一语言树同一页的相对链接（rel_path 为树内相对路径，'' 为首页；
    rel_path=None 表示无对应页，不生成切换链接）。
    中文页在深度 d 的目录时先 ../ 回到树根再进 en/；英文页要多一层 ../ 回中文树。"""
    if rel_path is None:
        return None
    depth = rel_path.count("/")
    if lang == "zh":
        return "../" * depth + "en/" + (rel_path or "index.html")
    return "../" * (depth + 1) + (rel_path or "index.html")


def _lang_boot(site, lang, alt_href):
    """<head> 内尽早执行的语言自动跳转：仅当 localStorage 里没有偏好时，
    按 navigator.language 决定（zh 开头 -> 中文，其余 -> 英文，默认英文）；
    自动决定会存下来，目标页不再跳转，绝不循环；爬虫一律不跳转。
    偏好键取 site.slug，各站互不干扰。"""
    lang_key = _storage_prefix(site) + "-lang"
    return (
        "<script>(function(){try{var k='" + lang_key + "';"
        "if(localStorage.getItem(k))return;"
        "if(/bot|crawler|spider|crawling|slurp|facebookexternal|preview/i"
        ".test(navigator.userAgent||''))return;"
        "var want=(navigator.language||navigator.userLanguage||'en')"
        ".toLowerCase().indexOf('zh')===0?'zh':'en';"
        "localStorage.setItem(k,want);"
        f"if(want!==\"{lang}\")location.replace({json.dumps(alt_href)});"
        "}catch(e){}})();</script>")


def _lang_onclick(site, other):
    """语言切换链接的内联点击处理：同步写偏好（不能等 site.js 加载，
    否则目标页的自动跳转可能把用户弹回来）。偏好键取 site.slug。"""
    lang_key = _storage_prefix(site) + "-lang"
    return ("onclick=\"try{localStorage.setItem('" + lang_key + "','"
            + other + "')}catch(e){}\"")


def _nav_items(prefix, base="", lang="zh"):
    """prefix：首页为 ''，其它根页面为 'index.html'，
    子目录页为 '../index.html'（base 拼在前面）。
    精选与全部动态是两个页面（对标 AIHOT / 与 /all），不再是站内锚点。"""
    root = prefix or "index.html"
    all_page = root.replace("index.html", "all.html")
    if lang == "en":
        labels = [("featured", "Featured"), ("all", "All Items"),
                  ("hot", "Hot List"), ("daily", "Daily"), ("starred", "Saved")]
    else:
        labels = [("featured", "精选"), ("all", "全部动态"), ("hot", "热点榜"),
                  ("daily", "日报"), ("starred", "收藏")]
    icons = {"featured": "zap", "all": "list", "hot": "trend",
             "daily": "doc", "starred": "bookmark"}
    hrefs = {"featured": f"{base}{root}", "all": f"{base}{all_page}",
             "hot": f"{base}hot.html", "daily": f"{base}daily.html",
             "starred": f"{base}starred.html"}
    return [(key, label, icons[key], hrefs[key]) for key, label in labels]


def sidebar_html(site, active, prefix="", base="", lang="zh", alt_href=None):
    items = _nav_items(prefix, base, lang)
    links = "".join(
        f'<a class="side-link{" on" if key == active else ""}" href="{href}">'
        f'{icon(ic)}<span>{label}</span>'
        f'{"<span class=\"num\" id=\"starCount\"></span>" if key == "starred" else ""}</a>'
        for key, label, ic, href in items)
    more_links = (
        f'<a class="side-link{" on" if active == "more" else ""}" href="{base}more.html">{icon("user")}<span>{_L(lang, "我的", "My")}</span></a>'
        f'<a class="side-link" href="{base}weekly.html">{icon("calendar")}<span>{_L(lang, "周报", "Weekly")}</span></a>'
        f'<a class="side-link" href="{base}monthly.html">{icon("calendar")}<span>{_L(lang, "月报", "Monthly")}</span></a>'
        f'<a class="side-link{" on" if active == "changelog" else ""}" href="{base}changelog.html">{icon("doc")}<span>{_L(lang, "更新日志", "Changelog")}</span></a>'
        f'<a class="side-link{" on" if active == "about" else ""}" href="{base}about.html">{icon("rss")}<span>{_L(lang, "关于", "About")}</span></a>'
        f'<a class="side-link" href="{site["repo"]}/issues" target="_blank" rel="noopener">{icon("message")}<span>{_L(lang, "反馈", "Feedback")}</span></a>'
        f'<a class="side-link" href="{base}data/hot.json">{icon("code")}<span>{_L(lang, "数据 JSON", "Data JSON")}</span></a>')
    if lang == "en":
        subtitle = site.get("subtitle_en") or site.get("subtitle", "")
    else:
        subtitle = site.get("subtitle", "")
    lang_link = ""
    if alt_href:
        other = "en" if lang == "zh" else "zh"
        lang_link = (f'<a class="gh" href="{alt_href}" {_lang_onclick(site, other)}>'
                     f'{_L(lang, "English", "Chinese")}</a>')
    return (f'<aside class="sidebar"><a class="brand" href="{base}index.html">{_logo(32)}'
            f'<span><b>{esc(_name(site, lang))}</b><small>{esc(subtitle)}</small></span></a>'
            f'<nav aria-label="{_L(lang, "主导航", "Main navigation")}"><div class="nav-sec"><h3>{_L(lang, "内容", "Content")}</h3>{links}</div>'
            f'<div class="nav-sec"><h3>{_L(lang, "更多", "More")}</h3>{more_links}'
            f'</div></nav>'
            f'<div class="side-foot">'
            f'<a class="gh" href="{site["repo"]}" target="_blank" rel="noopener">{_L(lang, "GitHub 仓库", "GitHub Repo")}</a>'
            f'{lang_link}'
            f'{_theme_btn(lang)}'
            f'<p class="note">{_L(lang, "每天 " + esc(site["edition_time_cst"]) + " 出日报", "Daily digest at " + esc(site["edition_time_cst"]))}</p>'
            f'</div></aside>')


def rail_html(site, active, prefix="", base="", lang="zh", alt_href=None):
    items = _nav_items(prefix, base, lang)
    links = "".join(
        f'<a class="rail-link{" on" if key == active else ""}" href="{href}">'
        f'{icon(ic, 20)}<span>{label}</span></a>'
        for key, label, ic, href in items)
    links += (f'<a class="rail-link{" on" if active == "more" else ""}" href="{base}more.html">'
              f'{icon("user", 20)}<span>{_L(lang, "我的", "My")}</span></a>')
    # 语言切换只放侧栏左下角（.side-foot，与 GitHub 仓库同排），窄栏不再重复放。
    return (f'<aside class="rail"><a class="brand" href="{base}index.html" aria-label="{_L(lang, esc(_name(site, lang)) + " 首页", esc(_name(site, lang)) + " home")}">'
            f'{_logo(28)}</a><nav aria-label="{_L(lang, "主导航", "Main navigation")}">{links}</nav></aside>')


def _theme_btn(lang="zh"):
    return ('<button type="button" class="icon-btn theme-btn theme-cycle" aria-label="'
            + _L(lang, "外观：跟随系统（点击切换）", "Appearance: system (click to switch)") + '">'
            f'<span class="ic-moon">{icon("moon", 20)}</span>'
            f'<span class="ic-sun">{icon("sun", 20)}</span>'
            f'<span class="ic-monitor">{icon("monitor", 20)}</span></button>')


def topbar_html(site, active, prefix="", base="", lang="zh", alt_href=None):
    if active in ("daily", "weekly", "monthly"):
        center = ('<span class="title">'
                  + {"daily": _L(lang, "日报", "Daily"),
                     "weekly": _L(lang, "周报", "Weekly"),
                     "monthly": _L(lang, "月报", "Monthly")}[active] + '</span>')
    else:
        root = prefix or "index.html"
        all_page = root.replace("index.html", "all.html")
        center = (f'<span class="switch">'
                  f'<a class="{"on" if active == "featured" else ""}" href="{base}{root}">{_L(lang, "精选", "Featured")}</a>'
                  f'<a class="{"on" if active == "all" else ""}" href="{base}{all_page}">{_L(lang, "全部", "All")}</a></span>')
    # 语言切换只放侧栏左下角（.side-foot，与 GitHub 仓库同排），顶栏不再重复放。
    return (f'<header class="topbar"><a class="brand" href="{base}index.html">{_logo(26)}<b>{esc(_name(site, lang))}</b></a>'
            f'{center}{_theme_btn(lang)}</header>')


def tabbar_html(active, prefix="", base="", lang="zh"):
    root = prefix or "index.html"
    all_page = root.replace("index.html", "all.html")
    tabs = [
        ("featured", _L(lang, "精选", "Featured"), "zap", f"{base}{root}"),
        ("hot", _L(lang, "热点", "Hot"), "trend", f"{base}hot.html"),
        ("daily", _L(lang, "日报", "Daily"), "doc", f"{base}daily.html"),
        ("all", _L(lang, "全部", "All"), "list", f"{base}{all_page}"),
        ("starred", _L(lang, "收藏", "Saved"), "bookmark", f"{base}starred.html"),
    ]
    links = "".join(
        f'<a class="{"on" if key == active else ""}" href="{href}">'
        f'{icon(ic, 20)}<span>{label}</span></a>'
        for key, label, ic, href in tabs)
    return f'<nav class="tabbar" aria-label="{_L(lang, "主导航", "Main navigation")}"><div class="tabbar-in">{links}</div></nav>'


def footer_html(site, base="", lang="zh"):
    name = esc(_name(site, lang))
    repo = esc(site.get("repo", ""))
    if lang == "en":
        p1 = (f"{name} is an aggregator and reading index. Titles and summaries "
              "belong to their original sources. Content is for reference "
              "only; full text is never republished.")
        note = site.get("footer_note_en", "")
    else:
        p1 = (f"{name} 是聚合摘要与阅读索引，标题与摘要版权归各来源所有。"
              "内容只作资讯参考；本站不转载全文。")
        note = site.get("footer_note", "")
    mcp_link = (f'<a href="{base}about.html">{_L(lang, "MCP 接入", "MCP Access")}</a>'
                if site.get("mcp_url") else "")
    tips = site.get("tips") or []
    tip_html = ""
    if tips:
        cards = "".join(
            f'<div class="tip-card"><img class="tip-qr" src="{base}{esc(t["image"])}" alt="{_L(lang, "赞赏码：", "Tip QR code: ")}{esc(t["label"])}" width="150" height="150">'
            f'<p class="tip-label">{esc(t["label"])}</p>'
            f'<p class="tip-addr">{esc(t["address"])}</p></div>'
            for t in tips
        )
        tip_html = (f'<div class="tip"><p class="tip-title">{_L(lang, "赞赏支持", "Support " + name)}</p>'
                    f'<div class="tip-cards">{cards}</div></div>')
    return (f'<footer class="foot"><p>{p1}</p>'
            + (f'<p>{esc(note)}</p>' if note else '')
            + f'<nav class="foot-links" aria-label="{_L(lang, "页脚链接", "Footer links")}">'
            f'<a href="{base}feed.xml">{_L(lang, "RSS 订阅", "RSS Feed")}</a>'
            f'{mcp_link}'
            f'<a href="{base}data/days/index.json">{_L(lang, "数据 JSON", "Data JSON")}</a>'
            f'<a href="{repo}">{_L(lang, "GitHub 仓库", "GitHub Repo")}</a>'
            f'<a href="{repo}/issues">{_L(lang, "反馈", "Feedback")}</a>'
            f'<a href="{base}more.html">{_L(lang, "我的", "My")}</a>'
            f'<a href="{base}about.html">{_L(lang, "关于", "About")}</a>'
            f'<a href="{base}terms.html">{_L(lang, "条款", "Terms")}</a>'
            f'<a href="{base}privacy.html">{_L(lang, "隐私", "Privacy")}</a></nav>'
            f'{tip_html}</footer>')


def page_open(site, active, title, description, prefix="", base="", canonical="",
              ld_items=None, page_cls="", ld_blocks=None, og_type="website",
              extra_head="", lang="zh", rel_path=None):
    """rel_path：本页在语言树内的相对路径（'' 为树首页）；传了才挂三件套 hreflang
    与语言切换/自动跳转（geo-audit 等无对应页的页面不传，走旧的两件套）。
    canonical 默认值保持旧行为：中文页无 canonical 参数时指向站根（枢纽页都应
    显式传自指 canonical，all.html 已于 2026-12-20 补上）；英文页默认指向
    en/ 树内同路径。"""
    site_url = site.get("url", "")
    if canonical:
        canon = canonical
    elif lang == "en":
        canon = site_url + "/en/" + (rel_path or "")
    else:
        canon = site_url + "/"
    alt_href = _alt_lang_href(lang, rel_path)
    if rel_path is not None:
        zh_url = site_url + "/" + rel_path
        en_url = site_url + "/en/" + rel_path
        hreflang = (f'<link rel="alternate" hreflang="zh-CN" href="{esc(zh_url)}">\n'
                    f'<link rel="alternate" hreflang="en" href="{esc(en_url)}">\n'
                    f'<link rel="alternate" hreflang="x-default" href="{esc(en_url)}">\n')
    else:
        hreflang = (f'<link rel="alternate" hreflang="zh-CN" href="{esc(canon)}">\n'
                    f'<link rel="alternate" hreflang="x-default" href="{esc(canon)}">\n')
    feed_href = site_url + ("/en/feed.xml" if lang == "en" else "/feed.xml")
    locale = "en_US" if lang == "en" else "zh_CN"
    alt_locale = "zh_CN" if lang == "en" else "en_US"
    og = (f'<meta property="og:title" content="{esc(title)}">\n'
          f'<meta property="og:description" content="{esc(description)}">\n'
          f'<meta property="og:type" content="{og_type}">\n'
          f'<meta property="og:url" content="{esc(canon)}">\n'
          f'<meta property="og:locale" content="{locale}">\n'
          f'<meta property="og:locale:alternate" content="{alt_locale}">\n'
          f'<meta property="og:image" content="{site_url}/og.png">\n'
          f'<meta property="og:image:width" content="1200">\n'
          f'<meta property="og:image:height" content="630">\n'
          f'<meta name="twitter:card" content="summary_large_image">\n'
          f'<meta name="twitter:title" content="{esc(title)}">\n'
          f'<meta name="twitter:description" content="{esc(description)}">\n'
          f'<meta name="twitter:image" content="{site_url}/og.png">\n')
    ld = {"@context": "https://schema.org", "@type": "WebSite",
          "name": _name(site, lang),
          "url": site_url + "/en/" if lang == "en" else site_url,
          "inLanguage": "en" if lang == "en" else "zh-CN",
          "description": (site.get("description_en") or site.get("description", ""))
          if lang == "en" else site.get("description", "")}
    ld_parts = [json.dumps(ld, ensure_ascii=False)]
    if ld_items:
        item_url_base = site_url + ("/en/items/" if lang == "en" else "/items/")
        items_ld = {"@context": "https://schema.org", "@type": "ItemList",
                    "itemListElement": [
                        {"@type": "ListItem", "position": i + 1,
                         "name": ((it.get("en_title") or it["title"]) if lang == "en"
                                  else (it.get("zh_title") or it["title"])),
                         "url": item_url_base + it["id"] + ".html"}
                        for i, it in enumerate(ld_items[:10])]}
        ld_parts.append(json.dumps(items_ld, ensure_ascii=False))
    for block in (ld_blocks or []):
        ld_parts.append(json.dumps(block, ensure_ascii=False))
    ld_html = "".join(
        f'<script type="application/ld+json">{part}</script>\n' for part in ld_parts)
    boot = theme_boot(site) + (_lang_boot(site, lang, alt_href) if alt_href else "")
    return (f"<!DOCTYPE html>\n<html lang=\"{'en' if lang == 'en' else 'zh-CN'}\"><head><meta charset=\"utf-8\">\n"
            f"<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"<title>{esc(title)}</title>\n"
            f"<meta name=\"description\" content=\"{esc(description)}\">\n"
            f'<link rel="canonical" href="{esc(canon)}">\n'
            f"{hreflang}"
            f'<meta name="robots" content="index, follow, max-image-preview:large">\n'
            f'<link rel="alternate" type="application/rss+xml" title="{esc(_name(site, lang))}" href="{feed_href}">\n'
            f"{extra_head}"
            f'<link rel="icon" type="image/svg+xml" href="{base}favicon.svg">\n'
            f'<link rel="apple-touch-icon" href="{base}apple-touch-icon.png">\n'
            f"{og}"
            f'{ld_html}'
            f"{boot}<link rel=\"stylesheet\" href=\"{base}assets/site.css\"></head>\n<body>"
            f'<div class="shell">{sidebar_html(site, active, prefix, base, lang, alt_href)}{rail_html(site, active, prefix, base, lang, alt_href)}'
            f'<div class="main">{topbar_html(site, active, prefix, base, lang, alt_href)}<div class="page{page_cls}">')


def page_close(site, active, prefix="", base="", lang="zh"):
    to_top = (f'<button type="button" class="to-top" id="toTop" aria-label="{_L(lang, "回到顶部", "Back to top")}">'
              f'{icon("arrow-up", 18)}</button>')
    return (f"{footer_html(site, base, lang)}</div></div></div>{to_top}{tabbar_html(active, prefix, base, lang)}<script src='{base}assets/site.js'></script>{ANALYTICS}{CLARITY}</body></html>\n")


def day_header(d, items, today, aside=False, lang="zh"):
    is_today = d == today
    if lang == "en":
        date_txt = f"{MONTHS_SHORT_EN[d.month - 1]} {d.day}"
        name = "Today" if is_today else date_txt
        wd_short, wd_full = WEEKDAYS_SHORT_EN[d.weekday()], WEEKDAYS_EN[d.weekday()]
    else:
        date_txt = f"{d.month}月{d.day}日"
        name = "今天" if is_today else date_txt
        wd_short, wd_full = WEEKDAYS_SHORT[d.weekday()], WEEKDAYS[d.weekday()]
    cls = "day-head is-today" if is_today else "day-head"
    toggle = (f'<button type="button" class="dh-toggle" aria-label="{_L(lang, "收起/展开这一天", "Collapse/expand this day")}">'
              f'{icon("chevron-down", 14)}</button>')
    aside_html = ('<span class="dh-aside"><button type="button" class="toggle-chip unread-toggle">'
                  f'{_L(lang, "只看未读", "Unread only")}</button></span>') if aside else ""
    return (f'<header class="{cls}">'
            f'<span class="dh-name">{name}</span>'
            f'<span class="dh-date">{date_txt}</span>'
            f'{toggle}'
            f'<span class="dh-wd dh-wd-short">{wd_short}</span>'
            f'<span class="dh-wd dh-wd-full">{wd_full}</span>'
            f'<span class="dh-count"><b class="num">{len(items)}</b> {_L(lang, "条", "items")}</span>{aside_html}</header>')


def _norm_title(title):
    """标题归一化：去标点/空白/大小写，供同事件归组比较用。"""
    t = (title or "").lower()
    t = re.sub(r"[\s\-_·•|/\\:;,.!?？！。、，；：（）()\[\]{}“”\"'‘’<>《》]+", "", t)
    return t


def group_similar(items):
    """保守版同事件归组（B13）：只合并同一来源、同一天、标题归一化后相同
    或仅差后缀（短的是长的的前缀，且长度比 ≥0.8；归一化后至少 10 字）。
    返回 [{main, extra:[...]}]，顺序不变；跨来源不合并。"""
    groups = []
    for it in items:
        pub = it["_pub"].astimezone(CST).date()
        key = (it.get("source_id", ""), pub)
        norm = _norm_title(it.get("zh_title") or it["title"])
        merged = False
        if len(norm) >= 10:
            for g in groups:
                m = g["main"]
                if (m.get("source_id", ""), m["_pub"].astimezone(CST).date()) != key:
                    continue
                mnorm = _norm_title(m.get("zh_title") or m["title"])
                if len(mnorm) < 10:
                    continue
                if norm == mnorm or (
                        (norm.startswith(mnorm) or mnorm.startswith(norm))
                        and min(len(norm), len(mnorm)) / max(len(norm), len(mnorm)) >= 0.8):
                    g["extra"].append(it)
                    merged = True
                    break
        if not merged:
            groups.append({"main": it, "extra": []})
    return groups


def _same_topic(a, b):
    """跨来源同事件判定（2026-11-11 把关新增）：归一化标题一短一长、
    短者是长者的前缀且至少 10 字 -> 同一事件（如两家媒体同报 UE 5.9 预览）。
    只用于精选/热点/日报的取前 N 去重，时间线不受影响。"""
    na = _norm_title(a.get("zh_title") or a["title"])
    nb = _norm_title(b.get("zh_title") or b["title"])
    if len(na) < 10 or len(nb) < 10:
        return False
    return na.startswith(nb) or nb.startswith(na)


def dedup_topics(items):
    """按顺序去重同事件条目，保留先出现的（调用前已按分数排好序）。"""
    kept = []
    for it in items:
        if any(_same_topic(it, k) for k in kept):
            continue
        kept.append(it)
    return kept


def timeline_slot(it, sel_ids, base="", lang="zh"):
    pub = it["_pub"].astimezone(CST)
    badge = it["id"] in sel_ids
    return (f'<li class="slot" data-category="{esc(it["category"])}">'
            f'<time class="slot-time" datetime="{pub.isoformat()}">{pub.strftime("%H:%M")}</time>'
            f'<span class="rail" aria-hidden="true"></span>'
            f'{feed_item(it, badge=badge, base=base, lang=lang)}</li>')


def timeline_group_slot(group, sel_ids, base="", lang="zh"):
    """归组后的时间线格：主卡 + “另有 N 篇报道”展开（B13）。"""
    main = group["main"]
    extra = group["extra"]
    slot = timeline_slot(main, sel_ids, base, lang)
    if not extra:
        return slot
    n = len(extra)
    rows = "".join(
        f'<li><a href="{base}items/{esc(e["id"])}.html">'
        f'{esc((e.get("en_title") or e["title"]) if lang == "en" else (e.get("zh_title") or e["title"]))}</a>'
        f'<span class="ge-time">{esc(e["_pub"].astimezone(CST).strftime("%H:%M"))}</span></li>'
        for e in extra)
    toggle = (f'<button type="button" class="group-toggle" aria-expanded="false">'
              f'{f"另有 {n} 篇报道" if lang == "zh" else f"{n} more reports"} <span aria-hidden="true">▾</span></button>')
    extra_html = (f'<div class="group-extra" hidden><ul class="group-extra-list">{rows}</ul></div>')
    # 把展开区插进主卡的 article 末尾之前：直接拼在 slot 的 </li> 之前
    return slot[:-5] + toggle + extra_html + "</li>"


# 首页首屏服务端渲染的时间线条数上限（见 render_index 里的说明）
INDEX_SSR_SLOTS = 20


def _tl_sections(items, sel_ids, lang="zh"):
    """时间线按天分组渲染（首页精选 feed 与全部动态页共用）。
    首屏只渲染前 INDEX_SSR_SLOTS 条（全渲染会让单文件超过推送上限）；
    其余由 JS 分页按需从 data/days/ 取。日期头上的条数按已渲染的算，
    否则 JS 追加时再累加会把数算重。"""
    rendered = items[:INDEX_SSR_SLOTS]
    groups = group_similar(rendered)
    days = {}
    for g in groups:
        days.setdefault(g["main"]["_pub"].astimezone(CST).date(), []).append(g)
    day_counts = {}
    for it in rendered:
        d = it["_pub"].astimezone(CST).date()
        day_counts[d] = day_counts.get(d, 0) + 1
    today = datetime.now(CST).date()
    tl_sections = ""
    for n, (d, gs) in enumerate(days.items()):
        slots = "".join(timeline_group_slot(g, sel_ids, lang=lang) for g in gs)
        fake_items = [None] * day_counts[d]
        tl_sections += (f'<section class="day-sec" data-date="{d.isoformat()}">'
                        f'{day_header(d, fake_items, today, aside=(n == 0), lang=lang)}'
                        f'<ol class="day-list">{slots}</ol></section>')
    return tl_sections


def en_view(it):
    """英文渲染用的浅拷贝：带 reason_en/category_label_en/tags_en 的实时条目
    换成英文版；pub_item_en 产出的已英文化字典（reason 等字段本身已是英文、
    没有 reason_en 键）原样保留。标题/简介由 feed_item 按 lang 自行切换。"""
    v = dict(it)
    if "reason_en" in it:
        v["reason"] = it["reason_en"] or ""
    if "category_label_en" in it:
        v["category_label"] = it["category_label_en"] or it.get("category", "")
    if "tags_en" in it:
        v["tags"] = it["tags_en"] or []
    return v


# 主页面专属 meta description（2026-12-11 流量改进）：此前 hot/all/starred/
# more/changelog/archive/about/terms/privacy 共用同一条站点描述，搜索结果里
# 无法区分页面；每页给一条贴合自身内容的双语描述（英文版零中文）。
PAGE_DESCRIPTIONS = {
    # 首页专属描述（2026-12-21 流量改进）：此前直接用 config 的站点长描述，
    # 英文 365 字、中文 123 字，搜索结果里必然截断；压到英文 152 字、
    # 中文 63 字，关键词（online tools / 在线工具网站）放句首。
    "index": ("每天发现能直接用的在线工具网站：转换器、计算器、图片与代码工具，点开就在浏览器里用，每半小时更新。不收文章、新闻和下载类应用。",
              "New online tools you can use right in your browser — converters, calculators, image and code tools, updated every 30 minutes. No downloads, no articles."),
    "hot": ("今日最热的 20 个能直接用的工具网站，按热度排名，每半小时更新——只收点开就能用的工具，不收文章、新闻和下载类应用。",
            "The 20 hottest tool websites you can use right now, ranked by heat and updated every 30 minutes — only tools that work in the browser, no articles, news or downloads."),
    "all": ("最近 30 天收录的全部工具网站，按时间倒序，可按 AI、开发、设计、效率、数据、开源分类筛选与搜索，点开就能用。",
            "Every tool website collected in the past 30 days, newest first — filter or search by AI, developer, design, productivity, data and open-source tools you can use right away."),
    "starred": ("你收藏的工具网站保存在这里，只存在自己的浏览器里，不上传、不跨设备同步。",
                "Your saved tool websites, stored only in your own browser — nothing uploaded, no cross-device sync."),
    "more": ("收藏、外观、RSS 订阅、数据 JSON、日报周报月报与关于本站的入口都在这里。",
             "Saved items, appearance, RSS feed, data JSON, daily, weekly and monthly digests, and about this site — all in one place."),
    "changelog": ("工具站 HOT 每次改版的记录：收录规则、信源与页面功能的变化都在这里。",
                  "Every Tool Site HOT change on record: listing rules, sources and page features."),
    "archive": ("工具站 HOT 日报、周报与月报的往期合订本，按期号回看每天精选的能直接用的工具网站。",
                "Past daily, weekly and monthly digests of Tool Site HOT — browse each issue's picks of tool websites you can use right away."),
    "topics": ("按主题浏览能直接用的工具网站：AI、开发、设计、效率、数据、开源等标签下最近 30 天收录的工具。",
               "Browse tool websites you can use right away by topic — AI, developer, design, productivity, data, open source and more, from the past 30 days."),
    "about": ("工具站 HOT 是什么、怎么做、谁做的：只收点开就能用的工具网站的收录标准、信源与 MCP 接入说明。",
              "What Tool Site HOT is, how it works and who makes it — the listing standard for browser-ready tools, its sources and MCP access."),
    "terms": ("使用工具站 HOT 前请了解：本站只展示标题、一句简介与原文链接，不转载全文，内容版权归原作者。",
              "Before using Tool Site HOT: only titles, one-line summaries and outbound links are shown; full text is never republished and content belongs to its authors."),
    "privacy": ("工具站 HOT 如何对待你的数据：不收集、不上传个人信息，收藏与已读只保存在你自己的浏览器里。",
                "How Tool Site HOT treats your data: no personal information is collected or uploaded; saved and read records stay in your own browser."),
}


def _page_desc(site, lang, key):
    """取主页面专属描述；未知 key 回退站点描述。"""
    pair = PAGE_DESCRIPTIONS.get(key)
    if pair:
        return pair[1] if lang == "en" else pair[0]
    return (site.get("description_en") or site["description"]) if lang == "en" else site["description"]


def render_index(site, cats, cfg, src_by_id, selected, hot, timeline, generated_at, counts, lang="zh"):
    if lang == "en":
        selected = [en_view(it) for it in selected]
        hot = [en_view(it) for it in hot]
        timeline = [en_view(it) for it in timeline]
    sel_ids = {it["id"] for it in selected}
    cat_opts = "".join(
        f'<button type="button" class="chip" data-filter="{c["key"]}">{esc(c.get("label_en") or c["label"] if lang == "en" else c["label"])}</button>'
        for c in cats)
    cat_opts += f'<button type="button" class="chip" data-filter="official">{_L(lang, "官方", "Official")}</button>'
    search_html = (f'<div class="search" role="search">{icon("search", 16)}'
                   f'<input id="siteSearch" type="text" placeholder="{_L(lang, "搜索标题、摘要…", "Search titles and summaries…")}" '
                   f'maxlength="200" autocomplete="off" aria-label="{_L(lang, "搜索标题和摘要", "Search titles and summaries")}">'
                   f'<button type="button" class="clear" id="searchClear" aria-label="{_L(lang, "清空", "Clear")}">✕</button>'
                   f'<kbd>/</kbd></div>')
    search_trigger = (f'<button type="button" class="search-trigger" aria-label="{_L(lang, "打开搜索", "Open search")}">'
                      f'{icon("search", 16)}<span>{_L(lang, "搜索标题、摘要…", "Search titles and summaries…")}</span></button>')
    overlay_cats = "".join(
        f'<button type="button" class="chip" data-filter="{c["key"]}">{esc(c.get("label_en") or c["label"] if lang == "en" else c["label"])}</button>'
        for c in cats)
    overlay_cats += f'<button type="button" class="chip" data-filter="official">{_L(lang, "官方", "Official")}</button>'
    overlay_hot = "".join(
        f'<li><span class="rank{" r1" if i == 0 else (" r2" if i == 1 else (" r3" if i == 2 else ""))}">{i + 1}</span>'
        f'<a href="items/{esc(it["id"])}.html">{esc((it.get("en_title") or it["title"]) if lang == "en" else (it.get("zh_title") or it["title"]))}</a></li>'
        for i, it in enumerate(hot[:5]))
    overlay_html = (
        f'<div class="search-overlay" id="searchOverlay" hidden>'
        f'<div class="overlay-bar"><button type="button" class="icon-btn" id="overlayClose" aria-label="{_L(lang, "关闭搜索", "Close search")}">{icon("x", 20)}</button>'
        f'<div class="search overlay-search">{icon("search", 16)}'
        f'<input id="overlaySearch" type="text" placeholder="{_L(lang, "搜索标题、摘要…", "Search titles and summaries…")}" maxlength="200" autocomplete="off" aria-label="{_L(lang, "搜索标题和摘要", "Search titles and summaries")}">'
        f'<button type="button" class="clear" id="overlaySearchClear" aria-label="{_L(lang, "清空", "Clear")}">✕</button></div></div>'
        f'<div class="overlay-sec"><h3>{_L(lang, "最近搜索", "Recent searches")}</h3><div id="recentList"></div>'
        f'<button type="button" class="recent-clear" id="clearRecent">{_L(lang, "清除最近搜索", "Clear recent searches")}</button></div>'
        f'<div class="overlay-sec"><h3>{_L(lang, "按分类找", "Browse by category")}</h3><div class="overlay-cats">{overlay_cats}</div></div>'
        f'<div class="overlay-sec"><h3>{_L(lang, "正在热议", "Trending now")}</h3><ol class="overlay-hot">{overlay_hot}</ol></div>'
        f'</div>')
    sel_html = "".join(feed_item(it, badge=True, lang=lang) for it in selected) \
        or _L(lang, "<p>今日暂无达到精选门槛的条目。</p>", "<p>No items reached the curation bar today.</p>")
    top5 = hot[:5]
    hot_html = "".join(hot_row(it, i + 1, lang=lang) for i, it in enumerate(top5)) \
        or _L(lang, "<li>暂无热点。</li>", "<li>No hot topics yet.</li>")
    hot_more = ('<a class="hot-more" href="hot.html">'
                f'{_L(lang, "完整榜单", "Full ranking")} <span aria-hidden="true">→</span></a>') if len(hot) > 5 else ""
    tl_sections = _tl_sections(timeline, sel_ids, lang=lang)
    unread_row = ('<div class="unread-row"><button type="button" class="toggle-chip unread-toggle">'
                  f'{_L(lang, "只看未读", "Unread only")}</button></div>')
    # 给 JS 分页/搜索用的配置：打分参数 + 关键词标签映射 + 信源分级（供动态渲染卡片时算分/理由/标签）
    sc = cfg["scoring"]
    ih_cfg = {
        "base": sc["base"],
        "recency": sc["recency"],
        "tierBonus": sc["tier_bonus"],
        "devBonus": sc["dev_keyword_bonus"],
        "devCap": sc["dev_keyword_cap"],
        "devLabels": _no_cjk_keys(REASON_LABELS_EN) if lang == "en" else REASON_LABELS,
        "noiseKw": _no_cjk_list(sc["noise_keywords"]) if lang == "en" else sc["noise_keywords"],
        "noisePenalty": sc["noise_keyword_penalty"],
        "noiseFloor": sc["noise_keyword_floor"],
        "tagSlugs": TAG_SLUGS_EN if lang == "en" else TAG_SLUGS,
        "tiers": {sid: s.get("tier", "T2") for sid, s in src_by_id.items()},
    }
    cfg_json = json.dumps(ih_cfg, ensure_ascii=False)
    empty_state = (
        '<div id="noResult" class="empty-state" hidden>'
        f'<div class="empty-icon" id="noResultIcon">{icon("search", 40)}</div>'
        f'<h3 class="empty-title" id="noResultTitle">{_L(lang, "这个分类下暂无动态。", "No items in this category yet.")}</h3>'
        '<p class="empty-text" id="noResultText"></p>'
        '<div class="empty-actions">'
        f'<button type="button" class="empty-btn" data-empty-action="clear">{_L(lang, "清除筛选", "Clear filters")}</button>'
        f'<button type="button" class="empty-btn primary" data-empty-action="featured">{_L(lang, "去看精选", "See featured")}</button>'
        '</div></div>')
    # 枢纽页标题关键词前置（2026-12-22 流量改进）：此前品牌在前、无
    # online tools / 在线工具 关键词，搜索结果里与查询词不沾边；
    # 关键词放句首、品牌退到句尾，首页/热点/全部/主题四页同口径。
    title = (f'New Online Tools You Can Use in Your Browser · {site.get("title_en") or site["title"]}' if lang == "en"
             else f'在线工具网站发现 · 今日精选与热点榜 · {site["title"]}')
    description = _page_desc(site, lang, "index")
    lede = (f'Updated {esc(generated_at)} (Beijing time)<span class="lede-rest"> · {counts["total_7d"]} items in the past 7 days · '
            f'Featured {counts["selected"]} · Only titles and summaries are shown; click a title for details and the outbound link.</span>'
            if lang == "en" else
            f'更新于 {esc(generated_at)}（北京时间）<span class="lede-rest"> · 最近 7 天共 {counts["total_7d"]} 条 · '
            f'精选 {counts["selected"]} 条 · 只显示标题与摘要，点击标题查看详情，详情页里有原文链接。</span>')
    # 首页定位介绍（枢纽页真实内容，2026-12-13 每日流量改进）：中英各一份，
    # 英文零中文；带专题/日报/热点榜内链，帮搜索引擎与访客理解本站定位。
    if lang == "en":
        intro_html = ('<p class="lede">Tool Site HOT discovers newly launched tool websites '
                      'every day from Product Hunt, Hacker News Show and other launch sources. '
                      'Every listing is checked live and must work right in your browser — '
                      'no articles, no news, no downloads or installs. '
                      'Browse <a href="topics.html">by topic</a>, read '
                      '<a href="daily.html">today\'s daily digest</a>, or see '
                      '<a href="hot.html">the hot list</a>.</p>')
    else:
        intro_html = ('<p class="lede">工具站 HOT 每天从 Product Hunt、Hacker News Show 等信源'
                      '发现新上线的工具网站，实测能在浏览器里直接用才收录——不收文章、新闻和'
                      '需要下载安装的工具。按<a href="topics.html">专题浏览</a>、看'
                      '<a href="daily.html">今日日报</a>，或直接看<a href="hot.html">热点榜</a>。</p>')
    return (page_open(site, "featured", title, description, ld_items=selected, lang=lang, rel_path="")
            + f'<div class="m-title">{_L(lang, "精选", "Featured")}</div>'
            + f'<h1>{_L(lang, "精选", "Featured")}</h1>'
            + f'<p class="lede">{lede}</p>'
            + intro_html
            + f'<div class="filter-row"><div class="tabs" role="tablist" aria-label="{_L(lang, "分类筛选", "Filter by category")}">'
            f'<span class="tabs-thumb" id="tabsThumb"></span>'
            f'<button type="button" class="chip on" data-filter="all">{_L(lang, "全部", "All")}</button>{cat_opts}</div>'
            + search_trigger + search_html + '</div>'
            + overlay_html
            + f'<section class="card hot-card" id="hot" aria-labelledby="hot-topics">'
            f'<div class="hot-head"><h2 id="hot-topics"><span class="live" aria-hidden="true">'
            f'<span class="ping"></span><span class="dot"></span></span>{_L(lang, "当前热点", "Hot now")}</h2></div>'
            f'<ol class="hot-list hot-top5">{hot_html}</ol>'
            + hot_more
            + '</section>'
            + f'<div id="featured">{sel_html}</div>'
            + f'<div id="timeline">'
            + unread_row
            + tl_sections
            + '</div>'
            + f'<a class="more-row" href="all.html">{icon("list", 18)}'
            + f'<span class="m-label">{_L(lang, "查看全部动态", "See all items")}</span><span class="m-arrow">›</span></a>'
            + '<div id="searchResults" hidden>'
            + f'<div class="search-results-head"><h2>{_L(lang, "搜索结果", "Search results")}</h2><span class="sr-count" id="srCount"></span></div>'
            + '<div id="srList"></div></div>'
            + empty_state
            + '<div id="loadMoreSentinel"></div>'
            + '<div class="load-more-wrap" id="loadMoreWrap">'
            + f'<button type="button" class="load-more-btn" id="loadMoreBtn">{_L(lang, "加载更多", "Load more")}</button>'
            + '<p class="load-more-state" id="loadMoreState"></p></div>'
            + f'<p class="feed-end" id="feedEnd" hidden>{_L(lang, "已经到底了", "You have reached the end")}</p>'
            + f'<script id="ihConfig" type="application/json">{cfg_json}</script>'
            + page_close(site, "featured", lang=lang))


def render_all(site, cats, cfg, src_by_id, selected, hot, pool, generated_at, lang="zh"):
    """全部动态页（对标 AIHOT /all）：30 天全量按时间倒序、按天分组；
    首屏只渲染前 INDEX_SSR_SLOTS 条，其余由 JS 分页从 data/days/ 取。
    无精选区、无热点框；分类筛选与搜索与首页共用同一套 JS。"""
    if lang == "en":
        selected = [en_view(it) for it in selected]
        hot = [en_view(it) for it in hot]
        pool = [en_view(it) for it in pool]
    sel_ids = {it["id"] for it in selected}
    cat_opts = "".join(
        f'<button type="button" class="chip" data-filter="{c["key"]}">{esc(c.get("label_en") or c["label"] if lang == "en" else c["label"])}</button>'
        for c in cats)
    cat_opts += f'<button type="button" class="chip" data-filter="official">{_L(lang, "官方", "Official")}</button>'
    search_html = (f'<div class="search" role="search">{icon("search", 16)}'
                   f'<input id="siteSearch" type="text" placeholder="{_L(lang, "搜索标题、摘要…", "Search titles and summaries…")}" '
                   f'maxlength="200" autocomplete="off" aria-label="{_L(lang, "搜索标题和摘要", "Search titles and summaries")}">'
                   f'<button type="button" class="clear" id="searchClear" aria-label="{_L(lang, "清空", "Clear")}">✕</button>'
                   f'<kbd>/</kbd></div>')
    search_trigger = (f'<button type="button" class="search-trigger" aria-label="{_L(lang, "打开搜索", "Open search")}">'
                      f'{icon("search", 16)}<span>{_L(lang, "搜索标题、摘要…", "Search titles and summaries…")}</span></button>')
    overlay_cats = "".join(
        f'<button type="button" class="chip" data-filter="{c["key"]}">{esc(c.get("label_en") or c["label"] if lang == "en" else c["label"])}</button>'
        for c in cats)
    overlay_cats += f'<button type="button" class="chip" data-filter="official">{_L(lang, "官方", "Official")}</button>'
    overlay_hot = "".join(
        f'<li><span class="rank{" r1" if i == 0 else (" r2" if i == 1 else (" r3" if i == 2 else ""))}">{i + 1}</span>'
        f'<a href="items/{esc(it["id"])}.html">{esc((it.get("en_title") or it["title"]) if lang == "en" else (it.get("zh_title") or it["title"]))}</a></li>'
        for i, it in enumerate(hot[:5]))
    overlay_html = (
        f'<div class="search-overlay" id="searchOverlay" hidden>'
        f'<div class="overlay-bar"><button type="button" class="icon-btn" id="overlayClose" aria-label="{_L(lang, "关闭搜索", "Close search")}">{icon("x", 20)}</button>'
        f'<div class="search overlay-search">{icon("search", 16)}'
        f'<input id="overlaySearch" type="text" placeholder="{_L(lang, "搜索标题、摘要…", "Search titles and summaries…")}" maxlength="200" autocomplete="off" aria-label="{_L(lang, "搜索标题和摘要", "Search titles and summaries")}">'
        f'<button type="button" class="clear" id="overlaySearchClear" aria-label="{_L(lang, "清空", "Clear")}">✕</button></div></div>'
        f'<div class="overlay-sec"><h3>{_L(lang, "最近搜索", "Recent searches")}</h3><div id="recentList"></div>'
        f'<button type="button" class="recent-clear" id="clearRecent">{_L(lang, "清除最近搜索", "Clear recent searches")}</button></div>'
        f'<div class="overlay-sec"><h3>{_L(lang, "按分类找", "Browse by category")}</h3><div class="overlay-cats">{overlay_cats}</div></div>'
        f'<div class="overlay-sec"><h3>{_L(lang, "正在热议", "Trending now")}</h3><ol class="overlay-hot">{overlay_hot}</ol></div>'
        f'</div>')
    tl_sections = _tl_sections(pool, sel_ids, lang=lang)
    unread_row = ('<div class="unread-row"><button type="button" class="toggle-chip unread-toggle">'
                  f'{_L(lang, "只看未读", "Unread only")}</button></div>')
    sc = cfg["scoring"]
    ih_cfg = {
        "base": sc["base"],
        "recency": sc["recency"],
        "tierBonus": sc["tier_bonus"],
        "devBonus": sc["dev_keyword_bonus"],
        "devCap": sc["dev_keyword_cap"],
        "devLabels": _no_cjk_keys(REASON_LABELS_EN) if lang == "en" else REASON_LABELS,
        "noiseKw": _no_cjk_list(sc["noise_keywords"]) if lang == "en" else sc["noise_keywords"],
        "noisePenalty": sc["noise_keyword_penalty"],
        "noiseFloor": sc["noise_keyword_floor"],
        "tagSlugs": TAG_SLUGS_EN if lang == "en" else TAG_SLUGS,
        "tiers": {sid: s.get("tier", "T2") for sid, s in src_by_id.items()},
    }
    cfg_json = json.dumps(ih_cfg, ensure_ascii=False)
    empty_state = (
        '<div id="noResult" class="empty-state" hidden>'
        f'<div class="empty-icon" id="noResultIcon">{icon("search", 40)}</div>'
        f'<h3 class="empty-title" id="noResultTitle">{_L(lang, "这个分类下暂无动态。", "No items in this category yet.")}</h3>'
        '<p class="empty-text" id="noResultText"></p>'
        '<div class="empty-actions">'
        f'<button type="button" class="empty-btn" data-empty-action="clear">{_L(lang, "清除筛选", "Clear filters")}</button>'
        f'<button type="button" class="empty-btn primary" data-empty-action="featured">{_L(lang, "去看精选", "See featured")}</button>'
        '</div></div>')
    title = (f'All New Online Tools, Past 30 Days · {site.get("title_en") or site["title"]}' if lang == "en"
             else f'全部在线工具网站 · 最近 30 天收录 · {site["title"]}')
    description = _page_desc(site, lang, "all")
    lede = (f'Updated {esc(generated_at)} (Beijing time)<span class="lede-rest"> · {len(pool)} items in the past 30 days · '
            f'Only titles and summaries are shown; click a title for details and the outbound link.</span>'
            if lang == "en" else
            f'更新于 {esc(generated_at)}（北京时间）<span class="lede-rest"> · 最近 30 天共 {len(pool)} 条 · '
            f'只显示标题与摘要，点击标题查看详情，详情页里有原文链接。</span>')
    # 全部动态页介绍（2026-12-14 每日流量改进，同主题索引）：说明 30 天全量
    # 口径与收录标准，内链主题/热点榜；英文零中文。
    if lang == "en":
        intro_html = ('<p class="lede">This is the full 30-day stream of newly discovered '
                      'tool websites, newest first. Every entry was checked live and works '
                      'right in your browser — no articles, no news, nothing to download '
                      'or install. Filter by category above, browse '
                      '<a href="topics.html">by topic</a>, or jump to '
                      '<a href="hot.html">the hot list</a>.</p>')
    else:
        intro_html = ('<p class="lede">这里是最近 30 天发现的全部新工具网站，按时间倒序；'
                      '每条都实测过能在浏览器里直接用，不收文章、新闻和需要下载安装的工具。'
                      '可用上方分类筛选，也可以按<a href="topics.html">主题浏览</a>，或直接看'
                      '<a href="hot.html">热点榜</a>。</p>')
    # canonical 必须自指 all.html：此前中文版走 page_open 默认值指向站根，
    # 等于告诉搜索引擎本页是首页副本、不要单独收录（2026-12-20 流量轮修复）；
    # 同时补 ItemList（最新 10 条），与首页/热点榜/日报口径一致。
    site_url = site.get("url", "")
    return (page_open(site, "all", title, description, lang=lang, rel_path="all.html",
                      canonical=site_url + ("/en/all.html" if lang == "en" else "/all.html"),
                      ld_items=pool)
            + f'<div class="m-title">{_L(lang, "全部动态", "All Items")}</div>'
            + f'<h1>{_L(lang, "全部动态", "All Items")}</h1>'
            + f'<p class="lede">{lede}</p>'
            + intro_html
            + f'<div class="filter-row"><div class="tabs" role="tablist" aria-label="{_L(lang, "分类筛选", "Filter by category")}">'
            f'<span class="tabs-thumb" id="tabsThumb"></span>'
            f'<button type="button" class="chip on" data-filter="all">{_L(lang, "全部", "All")}</button>{cat_opts}</div>'
            + search_trigger + search_html + '</div>'
            + overlay_html
            + f'<div id="timeline">'
            + unread_row
            + tl_sections
            + '</div>'
            + '<div id="searchResults" hidden>'
            + f'<div class="search-results-head"><h2>{_L(lang, "搜索结果", "Search results")}</h2><span class="sr-count" id="srCount"></span></div>'
            + '<div id="srList"></div></div>'
            + empty_state
            + '<div id="loadMoreSentinel"></div>'
            + '<div class="load-more-wrap" id="loadMoreWrap">'
            + f'<button type="button" class="load-more-btn" id="loadMoreBtn">{_L(lang, "加载更多", "Load more")}</button>'
            + '<p class="load-more-state" id="loadMoreState"></p></div>'
            + f'<p class="feed-end" id="feedEnd" hidden>{_L(lang, "已经到底了", "You have reached the end")}</p>'
            + f'<script id="ihConfig" type="application/json">{cfg_json}</script>'
            + page_close(site, "all", lang=lang))


LAUNCH_DATE = datetime(2026, 1, 1, tzinfo=CST).date()


def issue_no(kind, date_iso):
    """期号从上线日（config 里 site.launch_date，main 中覆写 LAUNCH_DATE）起算：
    日报 = 上线天数；周报 = 上线周数；月报 = 上线月数。"""
    d = datetime.strptime(date_iso, "%Y-%m-%d").date()
    days = (d - LAUNCH_DATE).days + 1
    if kind == "daily":
        return days
    if kind == "weekly":
        return days // 7 + 1
    return (d.year - LAUNCH_DATE.year) * 12 + (d.month - LAUNCH_DATE.month) + 1


def render_period(site, kind, report, base="", prev=None, next_=None, canonical="", lang="zh", rel_path=None):
    """日报/周报/月报共用同一模板（B9）：kind 为 daily/weekly/monthly。
    report: {kind, date, date_iso, issue, summary, items}。
    prev/next: (label, href) 或 None。base 是到站根的目录前缀。
    rel_path 默认 kind.html；存档页由调用方传显式值。"""
    if lang == "en":
        labels = {"daily": ("Daily", "past 24 hours", "Today's picks"),
                  "weekly": ("Weekly", "past 7 days", "This week's picks"),
                  "monthly": ("Monthly", "past 30 days", "This month's picks")}
    else:
        labels = {"daily": ("日报", "过去 24 小时", "今日精选"),
                  "weekly": ("周报", "过去 7 天", "本周精选"),
                  "monthly": ("月报", "过去 30 天", "本月精选")}
    name, window, picked = labels[kind]
    if kind == "daily":
        sched_txt = (f"Published daily at {esc(site['edition_time_cst'])}" if lang == "en"
                     else f"每天 {esc(site['edition_time_cst'])} 出刊")
    elif kind == "weekly":
        sched_txt = _L(lang, "过去 7 天滚动精选，每半小时更新", "Rolling 7-day picks, updated every 30 minutes")
    else:
        sched_txt = _L(lang, "过去 30 天滚动精选，每半小时更新", "Rolling 30-day picks, updated every 30 minutes")
    items = [en_view(it) for it in report["items"]] if lang == "en" else report["items"]
    items_html = "".join(feed_item(it, rank=i + 1, base=base, lang=lang)
                         for i, it in enumerate(items)) \
        or (_L(lang, f"<p>{window}没有达到精选门槛的条目。</p>",
               f"<p>No items reached the curation bar in the {window}.</p>"))
    dt = None
    for fmt, val in (("%Y-%m-%d", report.get("date_iso", "")),
                     ("%Y年%m月%d日", report.get("date", "")),
                     ("%B %d, %Y", report.get("date", ""))):
        try:
            dt = datetime.strptime(val, fmt)
            break
        except ValueError:
            continue
    wd = (WEEKDAYS_EN if lang == "en" else WEEKDAYS)[dt.weekday()] if dt else ""
    nav = ""
    if prev or next_:
        pl = (f'<a href="{esc(prev[1])}">← {_L(lang, "上一期", "Previous issue")} · {esc(prev[0])}</a>') if prev else "<span></span>"
        nl = (f'<a class="dn-next" href="{esc(next_[1])}">{_L(lang, "下一期", "Next issue")} · {esc(next_[0])} →</a>') if next_ else ""
        nav = f'<nav class="daily-nav">{pl}{nl}</nav>'
    period_nav = (
        f'<p class="more-note">'
        f'<a href="{base}daily.html">{_L(lang, "日报", "Daily")}</a> · <a href="{base}weekly.html">{_L(lang, "周报", "Weekly")}</a> · '
        f'<a href="{base}monthly.html">{_L(lang, "月报", "Monthly")}</a> · <a href="{base}daily/archive.html">{_L(lang, "往期存档", "Archive")}</a></p>')
    # 日报/周报/月报介绍（枢纽页真实内容，2026-12-16 每日流量改进）：按窗口
    # 区分三类合辑，中英各一份、英文零中文，内链热点榜/专题/往期存档；
    # 存档页 base 为 ../，链接随 base 走。
    _period_intros = {
        "daily": (
            "日报从过去 24 小时新发现的工具网站里挑出最值得点开的一批：每条都实测"
            "能在浏览器里直接用，不收文章、新闻和需要下载安装的工具。想看此刻的"
            f'热度去<a href="{base}hot.html">热点榜</a>，按方向找去'
            f'<a href="{base}topics.html">专题</a>，错过往期可翻'
            f'<a href="{base}daily/archive.html">往期存档</a>。',
            "The daily digest picks the most worth-trying tool websites discovered in "
            "the past 24 hours. Every entry is checked live and must work right in "
            "your browser — no articles, no news, no downloads or installs. For what "
            f'is trending right now see the <a href="{base}hot.html">hot list</a>, '
            f'browse <a href="{base}topics.html">by topic</a>, or catch up in the '
            f'<a href="{base}daily/archive.html">archive</a>.'),
        "weekly": (
            "周报是过去 7 天的滚动精选：上线当天没被注意、之后持续有人用的工具"
            "网站会在这里浮上来。每条都实测能在浏览器里直接用，不收文章、新闻和"
            f'需要下载安装的工具。只想看今天的新工具看<a href="{base}daily.html">日报</a>，'
            f'按方向找去<a href="{base}topics.html">专题</a>，实时热度在'
            f'<a href="{base}hot.html">热点榜</a>。',
            "The weekly digest is a rolling selection from the past 7 days, surfacing "
            "tool websites that kept gaining users after launch day. Every entry is "
            "checked live and must work right in your browser — no articles, no news, "
            f'no downloads or installs. For today only, read the '
            f'<a href="{base}daily.html">daily digest</a>; browse '
            f'<a href="{base}topics.html">by topic</a> or check the live '
            f'<a href="{base}hot.html">hot list</a>.'),
        "monthly": (
            "月报是过去 30 天的滚动精选，窗口最长，适合一次补齐这个月最值得收藏"
            "的新工具网站。每条都实测能在浏览器里直接用，不收文章、新闻和需要下载"
            f'安装的工具。追新看<a href="{base}daily.html">日报</a>，看一周走势看'
            f'<a href="{base}weekly.html">周报</a>，按方向找去'
            f'<a href="{base}topics.html">专题</a>。',
            "The monthly digest is a rolling selection from the past 30 days — the "
            "longest window, and the fastest way to catch up on the month's most "
            "worth-saving new tool websites. Every entry is checked live and must "
            "work right in your browser — no articles, no news, no downloads or "
            f'installs. For the newest, read the <a href="{base}daily.html">daily '
            f'digest</a>; for the week\'s trend, the '
            f'<a href="{base}weekly.html">weekly digest</a>; or browse '
            f'<a href="{base}topics.html">by topic</a>.'),
    }
    _intro_zh, _intro_en = _period_intros[kind]
    intro_html = f'<p class="lede">{_intro_en if lang == "en" else _intro_zh}</p>'
    if rel_path is None:
        rel_path = kind + ".html"
    brand = f'{esc(_name(site, lang))} {name}' if lang == "en" else f'{esc(_name(site, lang))}{name}'
    issue_txt = f'Issue No. {report["issue"]}' if lang == "en" else f'第 {report["issue"]} 期'
    meta = (f'{esc(report["date"])} {wd} · {sched_txt} · {len(items)} picks from the {window}'
            if lang == "en" else
            f'{esc(report["date"])} {wd} · {sched_txt} · {window}精选 {len(items)} 条')
    # 日报/周报/月报标题关键词前置（2026-12-24 流量改进）：此前品牌在前
    # （"Tool Site HOT Daily · 日期"），与枢纽页、专题页已修的同一毛病；
    # 改为新工具+周期词打头，日期与品牌随后，存档页同样生效。
    _title_kw = {"daily": ("今日新工具日报", "New Online Tools Daily Digest"),
                 "weekly": ("本周最佳新工具周报", "Best New Online Tools This Week"),
                 "monthly": ("本月最佳新工具月报", "Best New Online Tools This Month")}[kind]
    page_title = (f'{_title_kw[1]} · {report["date"]} · {_name(site, lang)}' if lang == "en"
                  else f'{_title_kw[0]} · {report["date"]} · {_name(site, lang)}')
    description = report.get("summary") or (site.get("description_en") or site["description"] if lang == "en" else site["description"])
    return (page_open(site, kind, page_title, description,
                      prefix="index.html", base=base,
                      canonical=canonical, ld_items=report["items"], page_cls=" page-reading",
                      lang=lang, rel_path=rel_path)
            + f'<div class="m-title">{name}</div>'
            + f'<div class="report-shell"><div class="masthead"><div class="mp-brand">'
            f'{_logo(44)}<b>{brand}</b><span class="mp-issue">{issue_txt}</span></div>'
            + f'<p class="mp-meta">{meta}</p>{period_nav}{intro_html}</div>'
            + f'<div class="well" style="margin-top:16px"><span class="kicker">{_L(lang, "速览", "At a glance")}</span>'
            f'<p>{esc(report["summary"])}</p></div>'
            + f'<h2 class="sec">{picked}{": " if lang == "en" else " "}{len(items)}{" items" if lang == "en" else " 条"}</h2>'
            + items_html + nav + "</div>"
            + page_close(site, kind, prefix="index.html", base=base, lang=lang))


def render_daily(site, daily, base="", prev=None, next_=None, canonical="", lang="zh", rel_path=None):
    report = dict(daily)
    report.setdefault("kind", "daily")
    report.setdefault("issue", issue_no("daily", daily.get("date_iso", LAUNCH_DATE.isoformat())))
    return render_period(site, "daily", report, base=base, prev=prev, next_=next_,
                         canonical=canonical, lang=lang, rel_path=rel_path)


def render_starred(site, lang="zh"):
    """收藏页（B3）：内容由 JS 从 localStorage 快照 + data/days/ 分块渲染，
    下架条目置灰并提示；导入/导出先不做。"""
    site_url = site.get("url", "")
    empty_state = (
        '<div id="starEmpty" class="empty-state" hidden>'
        f'<div class="empty-icon">{icon("bookmark", 40)}</div>'
        f'<h3 class="empty-title">{_L(lang, "还没有收藏", "No saved items yet.")}</h3>'
        f'<p class="empty-text">{_L(lang, "去点卡片右上角的书签，喜欢的动态就会出现在这里。", "Tap the bookmark on a card and the items you like will show up here.")}</p>'
        '<div class="empty-actions">'
        f'<a class="empty-btn primary" href="index.html">{_L(lang, "去看精选", "See featured")}</a>'
        '</div></div>')
    lede = (_L(lang, "收藏只保存在你的浏览器里（localStorage），换设备不会同步。",
               "Saved items live only in your browser (localStorage) and do not sync across devices.")
            + '<span class="lede-rest">'
            + _L(lang, "点开标题即记已读；下架的条目会置灰保留。",
                 "Opening a title marks it read; removed items stay greyed out.")
            + "</span>")
    title = (f'{site.get("title_en") or site["title"]} · Saved' if lang == "en"
             else f'{site["title"]} · 收藏')
    description = _page_desc(site, lang, "starred")
    return (page_open(site, "starred", title, description, prefix="index.html",
                      canonical=site_url + ("/en/starred.html" if lang == "en" else "/starred.html"),
                      lang=lang, rel_path="starred.html")
            + f'<div class="m-title">{_L(lang, "收藏", "Saved")}</div>'
            + f'<h1>{_L(lang, "收藏", "Saved")}</h1>'
            + f'<p class="lede">{lede}</p>'
            + '<div id="starList"></div>'
            + empty_state
            + page_close(site, "starred", prefix="index.html", lang=lang))


def render_more(site, changelog_version, lang="zh"):
    """“我的”页（B4）：收藏、外观、数据、更新日志、反馈、RSS、关于等入口收在一起。"""
    site_url = site.get("url", "")
    star_row = (
        f'<a class="more-row" href="starred.html">{icon("bookmark", 18)}'
        f'<span class="m-label">{_L(lang, "收藏", "Saved")}</span>'
        f'<span class="m-val"><span id="moreStarCount">0</span> {_L(lang, "条", "items")}</span>'
        f'<span class="m-arrow">›</span></a>')
    theme_seg = (
        f'<div class="more-row" style="cursor:default">{icon("sun", 18)}'
        f'<span class="m-label">{_L(lang, "外观", "Appearance")}</span>'
        f'<span class="theme-seg" role="group" aria-label="{_L(lang, "外观", "Appearance")}">'
        f'<span class="theme-seg-thumb" id="themeSegThumb"></span>'
        f'<button type="button" data-theme-opt="dark">{_L(lang, "深色", "Dark")}</button>'
        f'<button type="button" data-theme-opt="system">{_L(lang, "跟随系统", "System")}</button>'
        f'<button type="button" data-theme-opt="light">{_L(lang, "浅色", "Light")}</button>'
        f'</span></div>')
    data_row = (
        f'<a class="more-row" href="feed.xml">{icon("rss", 18)}'
        f'<span class="m-label">{_L(lang, "RSS 订阅", "RSS Feed")}</span><span class="m-val">feed.xml</span>'
        f'<span class="m-arrow">›</span></a>'
        f'<a class="more-row" href="data/days/index.json">{icon("code", 18)}'
        f'<span class="m-label">{_L(lang, "数据 JSON", "Data JSON")}</span><span class="m-val">{_L(lang, "30 天全量", "Full 30 days")}</span>'
        f'<span class="m-arrow">›</span></a>')
    about_rows = (
        f'<a class="more-row" href="about.html">{icon("rss", 18)}'
        f'<span class="m-label">{_L(lang, "关于 " + site["name"], "About " + _name(site, lang))}</span><span class="m-arrow">›</span></a>'
        f'<a class="more-row" href="changelog.html">{icon("doc", 18)}'
        f'<span class="m-label">{_L(lang, "更新日志", "Changelog")}</span>'
        f'<span class="dot-red" id="changelogDot" data-changelog-version="{esc(changelog_version)}" hidden></span>'
        f'<span class="m-arrow">›</span></a>'
        f'<a class="more-row" href="{site["repo"]}/issues" target="_blank" rel="noopener">{icon("message", 18)}'
        f'<span class="m-label">{_L(lang, "反馈", "Feedback")}</span><span class="m-val">GitHub Issues</span>'
        f'<span class="m-arrow">›</span></a>'
        f'<a class="more-row" href="terms.html">{icon("doc", 18)}'
        f'<span class="m-label">{_L(lang, "条款", "Terms")}</span><span class="m-arrow">›</span></a>'
        f'<a class="more-row" href="privacy.html">{icon("doc", 18)}'
        f'<span class="m-label">{_L(lang, "隐私", "Privacy")}</span><span class="m-arrow">›</span></a>')
    title = (f'{site.get("title_en") or site["title"]} · My' if lang == "en"
             else f'{site["title"]} · 我的')
    description = _page_desc(site, lang, "more")
    note = (_L(lang, "RSS 用 feed.xml 订阅（精选 20 条，每半小时更新）。",
               "Subscribe to the RSS feed at feed.xml (top 20 featured, updated every 30 minutes).")
            + _L(lang, "想自己拉全量数据：<a href=\"data/days/index.json\">data/days/</a> 按天分块存放最近 30 天的条目，",
                 "For the full data: <a href=\"data/days/index.json\">data/days/</a> holds the last 30 days of items in per-day chunks,")
            + _L(lang, "<a href=\"data/hot.json\">data/hot.json</a> 是今日热点榜 Top 20。",
                 "<a href=\"data/hot.json\">data/hot.json</a> is today's top 20 hot list."))
    return (page_open(site, "more", title, description, prefix="index.html",
                      canonical=site_url + ("/en/more.html" if lang == "en" else "/more.html"),
                      lang=lang, rel_path="more.html")
            + f'<div class="m-title">{_L(lang, "我的", "My")}</div>'
            + f'<h1>{_L(lang, "我的", "My")}</h1>'
            + f'<p class="lede">{_L(lang, "收藏、外观、数据与关于，都在这里。", "Saved items, appearance, data and about — all in one place.")}</p>'
            + f'<section class="more-sec"><h2>{_L(lang, "内容", "Content")}</h2>{star_row}'
            f'<a class="more-row" href="daily/archive.html">{icon("calendar", 18)}'
            f'<span class="m-label">{_L(lang, "往期日报", "Past digests")}</span><span class="m-arrow">›</span></a>'
            f'<a class="more-row" href="weekly.html">{icon("calendar", 18)}'
            f'<span class="m-label">{_L(lang, "周报", "Weekly")}</span><span class="m-arrow">›</span></a>'
            f'<a class="more-row" href="monthly.html">{icon("calendar", 18)}'
            f'<span class="m-label">{_L(lang, "月报", "Monthly")}</span><span class="m-arrow">›</span></a></section>'
            + f'<section class="more-sec"><h2>{_L(lang, "外观", "Appearance")}</h2>{theme_seg}</section>'
            + f'<section class="more-sec"><h2>{_L(lang, "数据与订阅", "Data & subscriptions")}</h2>{data_row}'
            f'<p class="more-note">{note}</p></section>'
            + f'<section class="more-sec"><h2>{_L(lang, "关于本站", "About this site")}</h2>{about_rows}</section>'
            + page_close(site, "more", prefix="index.html", lang=lang))


def render_changelog(site, entries, lang="zh"):
    """更新日志页（B6）：由 data/changelog.json 驱动；打开即记为已读（JS）。
    英文版用条目的 title_en/items_en（缺失时回退中文）。"""
    site_url = site.get("url", "")
    latest = entries[0]["version"] if entries else ""
    items_html = ""
    for e in entries:
        title_e = (e.get("title_en") or e.get("title", "")) if lang == "en" else e.get("title", "")
        items_e = (e.get("items_en") or e.get("items", [])) if lang == "en" else e.get("items", [])
        lis = "".join(f"<li>{esc(x)}</li>" for x in items_e)
        items_html += (
            f'<article class="cl-item"><h3>{esc(title_e)}</h3>'
            f'<p class="cl-date">{esc(e.get("date", ""))}</p>'
            f"<ul>{lis}</ul></article>")
    title = (f'Changelog — Listing Rules, Sources and Site Updates · {_name(site, lang)}' if lang == "en"
             else f'更新日志——收录规则、信源与站点变化 · {_name(site, lang)}')
    description = _page_desc(site, lang, "changelog")
    return (page_open(site, "changelog", title, description, prefix="index.html",
                      canonical=site_url + ("/en/changelog.html" if lang == "en" else "/changelog.html"),
                      lang=lang, rel_path="changelog.html")
            + f'<div class="m-title">{_L(lang, "更新日志", "Changelog")}</div>'
            + f'<h1>{_L(lang, "更新日志", "Changelog")}</h1>'
            + f'<p class="lede">{_L(lang, site["name"] + " 每次改版都记在这里。", "Every " + _name(site, lang) + " change is recorded here.")}</p>'
            + f'<div id="changelogPage" data-changelog-version="{esc(latest)}">{items_html}</div>'
            + page_close(site, "changelog", prefix="index.html", lang=lang))


def render_archive(site, daily_entries, weekly_entries, monthly_entries, lang="zh"):
    """往期存档（B8/B9）：日报按月分组；周报、月报各列一组。
    英文版条目（date_short/file）由调用方按英文树准备。"""
    site_url = site.get("url", "")

    def month_groups(entries):
        groups = {}
        for e in entries:
            ym = e["date_iso"][:7]
            groups.setdefault(ym, []).append(e)
        return groups

    def row_html(e):
        issue_txt = f'Issue No. {e["issue"]}' if lang == "en" else f'第 {e["issue"]} 期'
        count_txt = f'{e["count"]} items' if lang == "en" else f'{e["count"]} 条'
        return (f'<li><a href="{esc(e["file"])}"><span class="a-date">{e["date_short"]}</span>'
                f'<span class="a-issue">{issue_txt}</span>'
                f'<span class="a-count">{count_txt}</span></a></li>')

    def daily_section():
        if not daily_entries:
            return _L(lang, "<p>还没有往期日报——从今天开始攒。</p>",
                      "<p>No past digests yet — the collection starts today.</p>")
        out = ""
        for ym in sorted(month_groups(daily_entries), reverse=True):
            y, m = ym.split("-")
            rows = "".join(row_html(e) for e in month_groups(daily_entries)[ym])
            head = f"{MONTHS_EN[int(m) - 1]} {y}" if lang == "en" else f"{y}年{int(m)}月"
            out += (f'<div class="arch-month"><h3>{head}</h3>'
                    f'<ul class="arch-list">{rows}</ul></div>')
        return out

    def period_section(title, entries, label):
        if not entries:
            return ""
        rows = "".join(row_html(e) for e in entries)
        return (f'<div class="arch-month"><h3>{title}</h3>'
                f'<ul class="arch-list">{rows}</ul></div>')

    # 存档页标题关键词前置（2026-12-24 流量改进，同日报/周报/月报）。
    title = (f'New Online Tools Digest Archive · {_name(site, lang)}' if lang == "en"
             else f'新工具日报往期存档 · {_name(site, lang)}')
    description = _page_desc(site, lang, "archive")
    if lang == "en":
        lede = "The bound volumes of the daily, weekly and monthly digests."
        if site.get("launch_date"):
            lede += " Issue numbers count from the " + esc(site["launch_date"]) + " launch."
    else:
        lede = "日报、周报、月报的合订本。"
        if site.get("launch_date"):
            lede += "期号从 " + esc(site.get("launch_date", "")) + " 上线日起算。"
    return (page_open(site, "archive", title, description, prefix="index.html", base="../",
                      canonical=site_url + ("/en/daily/archive.html" if lang == "en" else "/daily/archive.html"),
                      lang=lang, rel_path="daily/archive.html")
            + f'<div class="m-title">{_L(lang, "往期存档", "Archive")}</div>'
            + f'<h1>{_L(lang, "往期存档", "Archive")}</h1>'
            + f'<p class="lede">{lede}</p>'
            + (f'<p class="hub-intro">Every issue below is a snapshot of the browser-ready tool websites we verified that day, week or month — converters, generators, calculators and editors you can open and use, never articles or downloads. Start from the <a href="../daily.html">latest daily digest</a>, browse by <a href="../topics.html">category</a>, or check the <a href="../hot.html">hot list</a> for what is trending now.</p>'
               if lang == "en" else
               f'<p class="hub-intro">下面每一期都是当天、当周或当月实测通过的工具网站合订本——点开就能在浏览器里用的转换器、生成器、计算器和编辑器，不收文章与下载类工具。想看最新一期去<a href="../daily.html">日报</a>，按分类找去<a href="../topics.html">专题</a>，想知道现在什么最热看<a href="../hot.html">热点榜</a>。</p>')
            + f'<h2 class="sec">{_L(lang, "日报", "Daily")}</h2>' + daily_section()
            + period_section(_L(lang, "周报", "Weekly"), weekly_entries, "周报")
            + period_section(_L(lang, "月报", "Monthly"), monthly_entries, "月报")
            + page_close(site, "archive", prefix="index.html", base="../", lang=lang))


# 专题页介绍（枢纽页真实内容，2026-12-12 每日流量改进）：按 slug 小写键，
# 中英各一份；英文版零中文。新标签无专属稿时用通用句兜底，保证每页都有介绍。
TOPIC_INTROS = {
    "ai": ("每天从 Product Hunt、Hacker News 等信源筛出的 AI 工具网站，点开就能在浏览器里用，不用下载安装。只收真正能用的工具，不收文章和发布公告。",
           "AI tools you can use right in your browser, screened daily from Product Hunt, Hacker News and other launch sources. Every listing is a working website — no downloads, no installs, no announcement posts."),
    "data": ("在线数据处理与分析工具：格式转换、清洗、可视化、核查，打开网页就能处理自己的文件。",
             "Online data tools for conversion, cleaning, visualization and verification. Open the page, drop in your file, get the result — nothing to install."),
    "design": ("浏览器里直接用的设计工具：生图、修图、配色、排版与素材处理。",
               "Design tools that run in the browser: image generation and editing, color, layout and asset processing, ready to use on open."),
    "free": ("明确可免费使用的在线工具，免注册或有免费额度的优先收录。",
             "Free online tools, prioritizing ones that work without signup or with a usable free tier."),
    "tools": ("综合工具合集，覆盖日常办公与生活里的小需求，全部点开即用。",
              "A general collection of handy web tools for work and everyday tasks, all usable the moment you open them."),
    "guide": ("带交互的在线指南型工具，能跟着步骤在网页里直接操作完成。",
              "Interactive guides you can follow and complete right in the page."),
    "developer": ("面向开发者的在线工具：调试、转换、生成与查询，免本地环境。",
                  "Developer tools that run online — debugging, conversion, generation and lookup without a local setup."),
    "assistant": ("AI 助手类网站，打开就能对话或完成具体任务。",
                  "AI assistant websites you can talk to or put to work immediately."),
    "launch": ("新近上线的工具网站，第一时间收录、实测可用后上榜。",
               "Recently launched tool websites, listed after a live check that they actually work."),
    "workflow": ("流程自动化与效率工具，帮你把重复步骤交给网页完成。",
                 "Workflow and automation tools that take repetitive steps off your plate, right in the browser."),
    "open-source": ("开源项目的在线可用版本，点开即用，不必自己部署。",
                    "Open-source projects with a hosted version you can use directly, no self-hosting required."),
    "automation": ("自动化工具与智能体工作台，网页内配置、网页内运行。",
                   "Automation tools and agent workbenches you configure and run in the browser."),
    "productivity": ("效率工具：记录、规划、专注与协作，打开就能开始。",
                     "Productivity tools for notes, planning, focus and collaboration — open and start."),
    "tutorial": ("教程型交互工具，边学边在网页里练。",
                 "Tutorial-style interactive tools: learn by doing, in the page."),
}
# 相关专题内链（按条目重叠度人工配对，键为规范化 slug）
TOPIC_RELATED = {
    "ai": ["assistant", "automation", "launch"],
    "assistant": ["ai", "productivity", "automation"],
    "automation": ["workflow", "ai", "productivity"],
    "workflow": ["automation", "productivity", "tools"],
    "productivity": ["workflow", "tools", "assistant"],
    "data": ["tools", "developer", "free"],
    "design": ["free", "ai", "tools"],
    "free": ["tools", "design", "data"],
    "tools": ["free", "data", "productivity"],
    "developer": ["open-source", "data", "tools"],
    "open-source": ["developer", "tools", "free"],
    "guide": ["tutorial", "tools", "free"],
    "tutorial": ["guide", "developer", "tools"],
    "launch": ["ai", "tools", "free"],
}


def _topic_key(slug):
    k = slug.lower()
    return "developer" if k == "development" else k



def render_topic(site, label, slug, items, lang="zh", all_topics=None):
    """主题页（B11）：某标签下的条目列表。"""
    site_url = site.get("url", "")
    if lang == "en":
        items = [en_view(it) for it in items]
    items_html = "".join(feed_item(it, base="../", lang=lang) for it in items) \
        or _L(lang, "<p>这个标签下暂时没有条目。</p>", "<p>No items under this topic yet.</p>")
    # 专题页标题/H1 关键词前置（2026-12-23 流量改进）：此前标题品牌在前
    # （"Tool Site HOT · #AI"）、H1 只有 "#AI"，与 12-22 枢纽页同口径
    # 补齐——主题词 + online tools / 在线工具网站 放句首，品牌退句尾。
    title = (f'{label} Tools You Can Use in Your Browser · {site.get("title_en") or site["title"]}'
             if lang == "en"
             else f'{label} 在线工具网站 · {site["title"]}')
    h1 = (f'{label} tools you can use in your browser' if lang == "en"
          else f'{label} 在线工具网站')
    # 主题页描述：每主题唯一，含条目数与头名工具；不用 News/新闻口径
    # （主题页是工具列表，不是新闻聚合）。
    def _disp_title(it):
        return ((it.get("en_title") or it["title"]) if lang == "en"
                else (it.get("zh_title") or it["title"]))
    top_titles = [_disp_title(it) for it in items[:3]]
    if lang == "en":
        description = (f'"{label}" tools you can use right away — {len(items)} tools. '
                       f'Top: {", ".join(top_titles)}.' if items
                       else f'"{label}" tools you can use right away — no tools listed yet.')
    else:
        description = (f"「{label}」主题共收录 {len(items)} 个能直接用的工具："
                       f"{'、'.join(top_titles)}。" if items
                       else f"「{label}」主题：能直接用的工具，暂未收录。")
    description = shorten(description, 160)
    _intro = TOPIC_INTROS.get(_topic_key(slug))
    if _intro:
        intro_text = _intro[1] if lang == "en" else _intro[0]
    elif lang == "en":
        intro_text = f'"{label}" tool websites you can use right in your browser — no downloads, no installs.'
    else:
        intro_text = f"「{label}」主题下能直接在浏览器里用的工具网站，不用下载安装。"
    intro_html = f'<p class="topic-intro">{esc(intro_text)}</p>'
    _by_key = {_topic_key(sl): (lb, sl) for lb, sl in (all_topics or [])}
    _rel = [_by_key[k] for k in TOPIC_RELATED.get(_topic_key(slug), []) if k in _by_key]
    if _rel:
        _links = " · ".join(f'<a href="{esc(sl)}.html">#{esc(lb)}</a>' for lb, sl in _rel)
        related_html = (f'<nav class="related-topics"><h2 class="sec">'
                        f'{_L(lang, "相关专题", "Related topics")}</h2><p>{_links}</p></nav>')
    else:
        related_html = ""
    return (page_open(site, "topics", title, description, prefix="index.html", base="../",
                      canonical=site_url + ("/en/topics/" if lang == "en" else "/topics/") + slug + ".html",
                      ld_items=items, lang=lang, rel_path="topics/" + slug + ".html")
            + f'<div class="m-title">#{esc(label)}</div>'
            + f'<h1>{esc(h1)}</h1>'
            + (f'<p class="lede">{len(items)} items · <a href="../topics.html">All topics →</a></p>'
               if lang == "en" else
               f'<p class="lede">共 {len(items)} 条 · <a href="../topics.html">全部主题 →</a></p>')
            + intro_html
            + items_html
            + related_html
            + page_close(site, "topics", prefix="index.html", base="../", lang=lang))


def render_topics_index(site, tag_counts, lang="zh"):
    """主题索引（B11）：全部标签 + 条数。"""
    site_url = site.get("url", "")
    rows = "".join(
        f'<a class="more-row" href="topics/{slug}.html">{icon("rss", 18)}'
        f'<span class="m-label">#{esc(label)}</span>'
        f'<span class="m-val">{n} {_L(lang, "条", "items")}</span><span class="m-arrow">›</span></a>'
        for label, slug, n in tag_counts)
    title = (f'Online Tools by Topic · {site.get("title_en") or site["title"]}' if lang == "en"
             else f'按主题浏览在线工具网站 · {site["title"]}')
    description = _page_desc(site, lang, "topics")
    # 主题索引介绍（枢纽页真实内容，2026-12-14 每日流量改进）：此前本页只有
    # 标签列表、正文不足 700 字；补中英介绍段说明收录口径并内链热点榜/日报，
    # 英文零中文。
    if lang == "en":
        intro_html = ('<p class="lede">Every topic below collects tool websites from the '
                      'past 30 days that you can open and use right in your browser — '
                      'AI tools, developer utilities, design, productivity, data and '
                      'open-source tools, each checked live before listing. No articles, '
                      'no downloads. Not sure where to start? See '
                      '<a href="hot.html">the hot list</a> or '
                      '<a href="daily.html">today\'s daily digest</a>.</p>')
    else:
        intro_html = ('<p class="lede">下面每个主题收录最近 30 天里能打开就用的工具网站'
                      '——AI、开发、设计、效率、数据、开源等方向，进榜前都实测过能在浏览器'
                      '里直接用，不收文章和需要下载安装的工具。不知道从哪看起，先看'
                      '<a href="hot.html">热点榜</a>或<a href="daily.html">今日日报</a>。</p>')
    # ItemList 列全部主题页（2026-12-20 流量轮补，与其他枢纽页口径一致）
    topics_ld = {"@context": "https://schema.org", "@type": "ItemList",
                 "itemListElement": [
                     {"@type": "ListItem", "position": i + 1, "name": label,
                      "url": site_url + ("/en/topics/" if lang == "en" else "/topics/")
                      + slug + ".html"}
                     for i, (label, slug, _n) in enumerate(tag_counts)]}
    return (page_open(site, "topics", title, description, prefix="index.html",
                      canonical=site_url + ("/en/topics.html" if lang == "en" else "/topics.html"),
                      lang=lang, rel_path="topics.html", ld_blocks=[topics_ld])
            + f'<div class="m-title">{_L(lang, "主题", "Topics")}</div>'
            + f'<h1>{_L(lang, "主题", "Topics")}</h1>'
            + f'<p class="lede">{_L(lang, "按标签浏览：点一个标签，看它下面最近 30 天的动态。", "Browse by tag: pick one to see its items from the past 30 days.")}</p>'
            + intro_html
            + (f'<section class="more-sec">{rows}</section>' if rows else _L(lang, "<p>暂无标签。</p>", "<p>No topics yet.</p>"))
            + page_close(site, "topics", prefix="index.html", lang=lang))


def render_simple_page(site, active, title, lede, blocks, canonical_path, lang="zh", rel_path=None, seo_title=None):
    """静态文案页（B5 关于 / C4 条款与隐私）共用骨架。seo_title 给定时
    用作 <title>（关键词前置），H1 仍用短 title。"""
    site_url = site.get("url", "")
    body = ""
    for h, paras in blocks:
        ps = "".join(f"<p>{p}</p>" for p in paras)
        body += (f'<h2 class="sec">{esc(h)}</h2>' if h else "") + ps
    page_title = seo_title or (f'{title} · {site.get("title_en") or site["title"]}' if lang == "en"
                               else f'{title} · {site["title"]}')
    description = _page_desc(site, lang, canonical_path.rsplit(".", 1)[0])
    return (page_open(site, active, page_title, description, prefix="index.html",
                      canonical=site_url + ("/en/" if lang == "en" else "/") + canonical_path,
                      lang=lang, rel_path=rel_path or canonical_path)
            + f'<div class="m-title">{esc(title)}</div>'
            + f'<h1>{esc(title)}</h1>'
            + f'<p class="lede">{esc(lede)}</p>'
            + body
            + page_close(site, active, prefix="index.html", lang=lang))


def render_about(site, lang="zh"):
    """关于页：正文段落走 config.json 的 about_blocks / about_blocks_en
    （新站填自己的文案）；mcp_url 非空时追加 MCP 接入段（双语）。"""
    name = _name(site, lang)
    mcp_url = site.get("mcp_url", "")
    if lang == "en":
        audience_en = site.get("audience_en", "")
        blocks = site.get("about_blocks_en") or [
            {"h": "About", "paras": [f"{name} is a hotspot site"
                                     + (f" for {audience_en}." if audience_en else ".")]},
            {"h": "How it works", "paras": [
                "Collect — public RSS sources, fetched every 30 minutes.",
                "Score — rule-based scoring (freshness, relevance, source tier), not AI scoring.",
                "Publish — only titles, summaries and outbound links are shown; full text is never republished."]},
        ]
        pairs = [(b.get("h", ""), b.get("paras", [])) for b in blocks]
        if mcp_url:
            pairs.append(("MCP access", [
                "This site offers an MCP (Model Context Protocol) endpoint so AI clients can check the hot list, "
                "the daily digest, and search recent items — returning only titles, one-line summaries and outbound links.",
                f"Endpoint: <code>{esc(mcp_url)}</code> (Streamable HTTP, no API key).",
                "Three tools: get_hot (current hot list), get_daily (latest daily digest), search_items (search recent items by keyword and category).",
                "All three tools accept a lang argument: Chinese by default, lang=en returns the English version.",
                "In Claude Desktop, for example, add an mcpServers entry to the config file with type http and the endpoint URL above."]))
        return render_simple_page(site, "about", "About",
                                  f"What {name} is, how it works, and who makes it.",
                                  pairs, "about.html", lang=lang,
                                  seo_title=f"About {name} — How We Find New Online Tools You Can Use in Your Browser")
    audience = site.get("audience", "")
    blocks = site.get("about_blocks") or [
        {"h": "定位", "paras": [f"{name} 是给{audience}看的热点站。"]},
        {"h": "怎么做", "paras": ["采集——公开 RSS 信源，每半小时拉一次。",
                            "打分——规则打分（时效、相关度、来源），不是 AI 打分。",
                            "出报——只展示标题、摘要与原文链接，不转载全文。"]},
    ]
    pairs = [(b.get("h", ""), b.get("paras", [])) for b in blocks]
    if mcp_url:
        pairs.append(("MCP 接入", [
            "本站提供 MCP（Model Context Protocol）接入点，AI 客户端可以直接查热点、日报、搜索最近动态——返回的同样只有标题、一句简介与原文链接。",
            f"端点：<code>{esc(mcp_url)}</code>（Streamable HTTP，无需密钥）。",
            "三个工具：get_hot（当前热点榜）、get_daily（最新一期日报）、search_items（按关键词与分类搜索最近动态）。",
            "三个工具都支持 lang 参数：默认返回中文，lang=en 返回英文版。",
            "以 Claude Desktop 为例，在配置文件里加一个 mcpServers 项，type 填 http，url 填上面这个端点即可。"]))
    return render_simple_page(site, "about", "关于", f"{name} 是什么、怎么做、谁做的。", pairs, "about.html",
                              seo_title=f"关于{name}——只收点开就能用的在线工具网站")


def render_terms(site, lang="zh"):
    if lang == "en":
        return render_simple_page(site, "terms", "Terms", "Please read this before using the site.", [
            ("", ["This site aggregates information from public RSS feeds; only titles, summaries and outbound links are shown, and full text is never republished.",
                  "Content belongs to the original authors.",
                  "If anything here is inappropriate or you would like content removed, please contact us via GitHub Issues and we will handle it promptly."]),
        ], "terms.html", lang=lang)
    return render_simple_page(site, "terms", "条款", "使用本站前请先了解这些。", [
        ("", ["本站为信息聚合，内容来自各家公开 RSS；站内只展示标题、摘要与原文链接，不转载全文。",
              "内容版权归原作者所有。",
              "如有内容不妥或希望下架，请通过 GitHub Issues 联系，我们会尽快处理。"]),
    ], "terms.html")


def render_privacy(site, lang="zh"):
    if lang == "en":
        return render_simple_page(site, "privacy", "Privacy", "How this site treats your data.", [
            ("", ["This site does not collect or upload any personal information.",
                  "Saved and read records live only in your own browser (localStorage); clearing browser data clears them."]),
        ], "privacy.html", lang=lang)
    return render_simple_page(site, "privacy", "隐私", "本站如何对待你的数据。", [
        ("", ["本站不收集、不上传任何个人信息。",
              "收藏与已读记录只保存在你自己的浏览器里（localStorage），清除浏览器数据即清除。"]),
    ], "privacy.html")


def render_item(site, it, related, is_selected, daily_issue, lang="zh"):
    """文章详情页（items/<id>.html）：只有标题、一句话简介、来源、评分、理由、标签、
    相关条目——不编造正文，不转载全文，不展示源站摘要或完整摘要原文。
    导读就是本站自己写的一句话简介（zh_oneliner / en_oneliner）；没有简介时
    只显示标题与链接，原文只通过“打开原文”按钮出去。"""
    site_url = site.get("url", "")
    if lang == "en":
        it = en_view(it)
        related = [en_view(r) for r in related]
        title = it.get("en_title") or it["title"]
        orig_title = it["title"] if (it.get("en_title") and it["en_title"] != it["title"]) else ""
        oneliner = it.get("en_oneliner") or ""
    else:
        title = it.get("zh_title") or it["title"]
        orig_title = it["title"] if (it.get("zh_title") and it["zh_title"] != it["title"]) else ""
        oneliner = it.get("zh_oneliner") or ""
    # 详情页描述补浏览器即用信号（2026-12-30 流量改进）：此前描述只有
    # 一句话简介（无简介时只有标题），Bing 收的全是英文详情页、摘要里
    # 看不出本站只收点开就能用的工具；补一句与收录标准一致的说明，
    # 历史详情页用 patch_item_desc_20261230.py 同步补齐。
    _desc_base = (oneliner or title).rstrip()
    if lang == "en":
        desc = _desc_base + ("" if _desc_base.endswith((".", "!", "?")) else ".") \
            + " Use it right in your browser — no install needed."
    else:
        desc = _desc_base + ("" if _desc_base.endswith(("。", "！", "？")) else "。") \
            + "点开就能在浏览器里用，无需下载安装。"
    pub = _pub_dt(it)
    domain = urllib.parse.urlparse(it["link"]).netloc
    canonical = f"{site_url}/{'en/' if lang == 'en' else ''}items/{it['id']}.html"
    mid_name = _L(lang, "精选", "Featured") if is_selected else _L(lang, "全部动态", "All Items")
    if is_selected:
        mid_href = "/en/" if lang == "en" else "/"
    else:
        mid_href = "/en/all.html" if lang == "en" else "/all.html"
    cat_label = it.get("category_label") or it.get("category", "")
    ld_blocks = [
        {"@context": "https://schema.org", "@type": "WebApplication",
         "name": title, "description": desc,
         "url": it["link"],
         "applicationCategory": cat_label,
         "datePublished": pub.astimezone(timezone.utc).isoformat(),
         "dateModified": pub.astimezone(timezone.utc).isoformat(),
         "inLanguage": "en" if lang == "en" else "zh-CN",
         "author": {"@type": "Organization", "name": it["source"]},
         "provider": {"@type": "Organization", "name": _name(site, lang)},
         "mainEntityOfPage": canonical},
        {"@context": "https://schema.org", "@type": "BreadcrumbList",
         "itemListElement": [
             {"@type": "ListItem", "position": 1, "name": _L(lang, "首页", "Home"),
              # 英文详情页面包屑首页须指 /en/（2026-12-26 流量改进）：
              # 此前恒指中文根，Bing 收的全是英文详情页，等于把英文枢纽
              # 的内链信号送回中文首页。
              "item": site_url + ("/en/" if lang == "en" else "/")},
             {"@type": "ListItem", "position": 2, "name": mid_name,
              "item": site_url + mid_href},
             {"@type": "ListItem", "position": 3, "name": title,
              "item": canonical}]},
    ]
    # 分类内链（2026-12-29 流量改进，补 12-28 恢复点）：详情页 meta 区
    # 此前没有指向分类枢纽页的链接，Bing 收的全是英文详情页、枢纽页
    # 未收录；分类链接把详情页内链信号送回同语言主题枢纽页。
    _cat_slug = {
        "zh": {"ai": "AI", "dev": "developer", "design": "design",
               "productivity": "productivity", "data": "data",
               "opensource": "open-source"},
        "en": {"ai": "AI", "dev": "Development", "design": "Design",
               "productivity": "Productivity", "data": "data",
               "opensource": "open-source"},
    }[lang].get(it.get("category", ""))
    cat_link = (f'<a class="cat-link" href="../topics/{_cat_slug}.html">{esc(cat_label)}</a>'
                if _cat_slug and cat_label else "")
    meta = (f'<span class="src">{esc(it["source"])}</span>' + cat_link
            + (f'<span class="off-tag">{_L(lang, "官方", "Official")}</span>' if it.get("tier") == "T1" else "")
            + f'<time>· {esc(fmt_cst_en(pub) if lang == "en" else fmt_cst(pub))}</time>'
            + (f'<span class="pick">{_L(lang, "精选", "Featured")}</span>' if is_selected else "")
            + f'<span class="sp">{score_pill(it["score"], lang)}</span>')
    orig_html = (f'<p class="item-en-title">{_L(lang, "原文标题：", "Original title: ")}{esc(orig_title)}</p>' if orig_title and not (lang == "en" and _CJK_RE.search(orig_title)) else "")
    # 导读：只显示本站自己写的一句话简介；没有简介时不展示任何源站摘要文字。
    guide_text = oneliner
    # 详情页上下文句（2026-12-31 流量改进）：此前导读区只有一句话简介，
    # Bing 收的全是英文详情页、正文里没有分类与「浏览器即用」的事实
    # 上下文；补一句带分类的说明，历史详情页用
    # patch_item_context_20261231.py 同步补齐。
    if lang == "en":
        context_text = (
            f"Listed under {cat_label} on {_name(site, lang)} — every tool "
            "here works right in your browser, no download or install needed."
            if cat_label and not _CJK_RE.search(cat_label) else
            f"Listed on {_name(site, lang)} — every tool here works right "
            "in your browser, no download or install needed.")
    else:
        context_text = (
            f"本站将其归入「{cat_label}」；{_name(site, lang)} 只收点开就能"
            "在浏览器里用的工具，无需下载安装。"
            if cat_label else
            f"{_name(site, lang)} 只收点开就能在浏览器里用的工具，无需下载安装。")
    context_html = f'<p class="item-context">{esc(context_text)}</p>'
    # 详情页标题补分类（2027-01-01 流量改进）：短标题（如只有工具名）
    # 在搜索结果里看不出是什么类工具；标题不足 45 字且有分类时补上
    # 分类名，长标题不补以免把品牌挤出截断区。历史详情页用
    # patch_item_title_20270101.py 同步补齐。
    page_title = f"{title} · {_name(site, lang)}"
    if (cat_label and len(title) < 45 and cat_label not in title
            and not (lang == "en" and _CJK_RE.search(cat_label))):
        page_title = f"{title} – {cat_label} · {_name(site, lang)}"
    reason_html = (f'<section class="item-sec"><h2>{_L(lang, "推荐理由", "Why this matters")}</h2>'
                   f'<p>{esc(it.get("reason", ""))}</p></section>' if it.get("reason") else "")
    tags_html = ""
    tags = it.get("tags") or []
    if tags:
        tags_html = ('<section class="item-sec"><h2>' + _L(lang, "主题", "Topics") + '</h2><div class="fi-tags">' + "".join(
            f'<a class="tag" href="../topics/{TAG_SLUGS_ALL.get(t, t)}.html">#{esc(t)}</a>'
            for t in tags[:3]) + '</div></section>')
    issue_html = ""
    if daily_issue:
        if lang == "en":
            issue_html = (f'<p class="item-source-line">Featured in '
                          f'<a href="../daily/{daily_issue["key"]}.html">Daily digest issue No. {daily_issue["issue"]} '
                          f'({esc(daily_issue["date"])})</a></p>')
        else:
            issue_html = (f'<p class="item-source-line">收录于'
                          f'<a href="../daily/{daily_issue["key"]}.html">日报第 {daily_issue["issue"]} 期'
                          f'（{esc(daily_issue["date"])}）</a></p>')
    related_html = ""
    if related:
        cards = "".join(feed_item(r, base="../", lang=lang) for r in related)
        related_html = (f'<section class="item-sec"><h2>{_L(lang, "相关条目", "Related items")}</h2>'
                        f'<div class="item-related-list">{cards}</div></section>')
    return (page_open(site, "all", page_title, desc,
                      prefix="index.html", base="../", canonical=canonical,
                      page_cls=" page-reading", ld_blocks=ld_blocks,
                      og_type="website",
                      lang=lang, rel_path=f"items/{it['id']}.html")
            + f'<article class="item-page" data-item-id="{esc(it["id"])}">'
            + f'<button type="button" class="item-back" id="backBtn" data-home="../index.html">{_L(lang, "← 返回", "← Back")}</button>'
            # 可见面包屑（2026-12-27 流量改进）：此前只有 JSON-LD 面包屑，
            # Bing 收的全是英文详情页、枢纽页未收录；可见面包屑把详情页
            # 内链明确指向同语言首页与精选/全部枢纽页。
            + f'<nav class="breadcrumb" aria-label="{_L(lang, "面包屑导航", "Breadcrumb")}">'
              f'<a href="../index.html">{_L(lang, "首页", "Home")}</a>'
              f'<span class="bc-sep" aria-hidden="true">›</span>'
              f'<a href="{"../index.html" if is_selected else "../all.html"}">{mid_name}</a>'
              f'<span class="bc-sep" aria-hidden="true">›</span>'
              f'<span aria-current="page">{esc(title)}</span></nav>'
            + f'<div class="item-meta">{meta}</div>'
            + f'<h1 class="item-h1">{esc(title)}</h1>'
            + orig_html
            + f'<div class="well item-guide"><span class="kicker">{_L(lang, "导读", "Summary")}</span>'
            + (f'<p>{esc(guide_text)}</p>' if guide_text else f'<p>{_L(lang, "这个工具暂无简介，点“打开工具”直接用。", "No summary for this tool yet — open the tool to use it.")}</p>')
            + context_html
            + '</div>'
            + reason_html
            + f'<div class="item-actions">'
            # 按钮文案（2026-12-26 流量改进）：本站只收能直接用的工具，
            # “打开原文”是新闻站说法，改为“打开工具”与定位一致。
            f'<a class="item-open-btn" href="{esc(it["link"])}" target="_blank" rel="noopener">{_L(lang, "打开工具 ↗", "Open tool ↗")}</a>'
            f'<button type="button" class="item-ghost-btn" id="itemStarBtn" data-id="{esc(it["id"])}" '
            f'data-title="{esc(title)}" data-link="{esc(it["link"])}" data-source="{esc(it["source"])}">'
            f'{icon("bookmark", 16)}<span>{_L(lang, "收藏", "Save")}</span></button>'
            f'<button type="button" class="item-ghost-btn" id="copyLinkBtn">{_L(lang, "复制链接", "Copy link")}</button>'
            f'<button type="button" class="item-ghost-btn" id="shareBtn" hidden>{_L(lang, "分享", "Share")}</button>'
            f'</div>'
            + f'<p class="item-source-line">{_L(lang, "来源：", "Source: ")}<b>{esc(it["source"])}</b> · {esc(domain)}</p>'
            + issue_html
            + tags_html
            + related_html
            + '</article>'
            + page_close(site, "all", prefix="index.html", base="../", lang=lang))


def render_404(site):
    """GitHub Pages 缺页处理：双语独立页（链接用绝对地址，任何缺页路径下都可用）。
    默认显示英文块；存了中文偏好或浏览器语言为 zh 时切中文块。"""
    site_url = site.get("url", "")
    lang_key = _storage_prefix(site) + "-lang"
    boot_404 = ('<script>(function(){try{var p=localStorage.getItem("' + lang_key + '");'
                'var zh=p?p==="zh":(navigator.language||"en").toLowerCase().indexOf("zh")===0;'
                'if(zh){document.getElementById("nf-en").hidden=true;'
                'document.getElementById("nf-zh").hidden=false;'
                'document.documentElement.lang="zh-CN";}}catch(e){}})();</script>')
    return (f"<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">\n"
            f"<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"<title>Page not found · {site.get('name_en') or site['name']}</title>\n"
            f"<meta name=\"description\" content=\"The page you are looking for does not exist.\">\n"
            f'<link rel="icon" type="image/svg+xml" href="{site_url}/favicon.svg">\n'
            f'<link rel="apple-touch-icon" href="{site_url}/apple-touch-icon.png">\n'
            f"{theme_boot(site)}<link rel=\"stylesheet\" href=\"{site_url}/assets/site.css\"></head>\n<body>"
            f'<div class="shell"><div class="main"><div class="page page-reading">'
            f'<div class="empty-state" style="margin-top:20vh">'
            f'<div class="empty-icon">{icon("search", 40)}</div>'
            f'<div id="nf-en">'
            f'<h3 class="empty-title">Page not found</h3>'
            f'<p class="empty-text">The link may be wrong, or this item has been removed.</p>'
            f'<div class="empty-actions">'
            f'<a class="empty-btn primary" href="{site_url}/en/index.html">Back to the homepage</a>'
            f'<a class="empty-btn" href="{site_url}/en/hot.html">See the hot list</a>'
            f'</div></div>'
            f'<div id="nf-zh" hidden>'
            f'<h3 class="empty-title">找不到这篇内容</h3>'
            f'<p class="empty-text">链接可能有误，或者这篇内容已经下架。</p>'
            f'<div class="empty-actions">'
            f'<a class="empty-btn primary" href="{site_url}/index.html">回首页</a>'
            f'<a class="empty-btn" href="{site_url}/hot.html">去看热点榜</a>'
            f'</div></div></div></div></div></div>{boot_404}{ANALYTICS}{CLARITY}</body></html>\n')


def render_hot(site, hot, generated_at, counts, cfg, lang="zh"):
    """完整热点榜：No.1 头条大卡 + No.2–3 次卡 + No.4–20 带 Delta 的行 + 方法说明（B1）。"""
    site_url = site.get("url", "")
    if lang == "en":
        hot = [en_view(it) for it in hot]
    sc = cfg["scoring"]
    hero = ""
    subs = ""
    rest = ""
    if hot:
        h0 = hot[0]
        latest = (h0.get("en_oneliner") or "") if lang == "en" else (h0.get("zh_oneliner") or "")
        hero_title = (h0.get("en_title") or h0["title"]) if lang == "en" else (h0.get("zh_title") or h0["title"])
        hero = (
            f'<article class="card hot-hero"><div class="hot-hero-top">'
            f'<span class="no-tag">NO.01</span>{hot_badges(h0, lang)}</div>'
            f'<h2><a href="items/{esc(h0["id"])}.html">'
            f'{esc(hero_title)}</a></h2>'
            f'<p class="hot-hero-meta">{esc(h0["source"])} · {esc(fmt_cst_en(_pub_dt(h0)) if lang == "en" else fmt_cst(_pub_dt(h0)))} · '
            f'{esc(h0["category_label"])}</p>'
            + (f'<p class="hot-hero-latest"><span class="k">{_L(lang, "最新进展", "Latest")}</span>{esc(shorten(latest, 110))}</p>'
               if latest else "")
            + f'<div class="hot-hero-foot"><span class="hot-big"><b class="num">{round(h0["hot_score"])}</b>{_L(lang, "热度", "Heat")}</span>'
            f'{hot_delta_html(h0, lang)}{score_pill(h0["score"], lang)}</div></article>')
    if len(hot) > 1:
        sub_cards = ""
        for i, it in enumerate(hot[1:3], start=2):
            sub_title = (it.get("en_title") or it["title"]) if lang == "en" else (it.get("zh_title") or it["title"])
            sub_cards += (
                f'<article class="card hot-sub"><div class="hot-sub-top">'
                f'<span class="no-tag">NO.{i:02d}</span>{hot_badges(it, lang)}</div>'
                f'<h3><a href="items/{esc(it["id"])}.html">'
                f'{esc(sub_title)}</a></h3>'
                f'<p class="hot-sub-meta">{esc(it["source"])} · {esc(fmt_cst_en(_pub_dt(it)) if lang == "en" else fmt_cst(_pub_dt(it)))}</p>'
                f'<div class="hot-sub-foot"><span class="hot-num"><b class="num">{round(it["hot_score"])}</b> {_L(lang, "热度", "Heat")}</span>'
                f'{hot_delta_html(it, lang)}</div></article>')
        subs = f'<div class="hot-sub-grid">{sub_cards}</div>'
    if len(hot) > 3:
        rows = "".join(hot_row(it, i + 1, pad=True, lang=lang) for i, it in enumerate(hot[3:], start=3))
        rest = (f'<section class="card hot-card" aria-labelledby="hot-rest" style="margin-top:12px">'
                f'<ol class="hot-list">{rows}</ol></section>')
    elif not hot:
        rest = _L(lang, "<p>暂无热点。</p>", "<p>No hot topics yet.</p>")
    rec = sc["recency"]
    kw_all = "、".join(sc["dev_keywords"])
    kw_en = ", ".join(k for k in sc["dev_keywords"] if k.isascii())
    if lang == "en":
        rec_txt = ", ".join(f'+{r["bonus"]} within {r["max_hours"]} hours' for r in rec)
        tier_txt = f'Official sources +{sc["tier_bonus"].get("T1", 0)}'
        if "T3" in sc["tier_bonus"]:
            tier_txt += f'; T3 sources {sc["tier_bonus"]["T3"]}'
        method = (
            f'<section class="well hot-method"><span class="kicker">How is heat calculated?</span>'
            f'<p>Each item is first scored by rules: base {sc["base"]} points; freshness ({rec_txt}); '
            f'{tier_txt}; each topic keyword hit ({kw_en}) '
            f'+{sc["dev_keyword_bonus"]}, capped at +{sc["dev_keyword_cap"]}; each noise keyword {sc["noise_keyword_penalty"]}, '
            f'floor {sc["noise_keyword_floor"]}; total capped at 100. Heat = score × {sc["decay_base"]}'
            f'^days (decaying daily), looking back {sc["hot_days"]} days only. Trends compare with the previous list: '
            f'up 2 or more places counts as rising, down 2 or more as cooling, a 1-place move as steady; '
            f'first-time entries are marked “New”.</p></section>')
    else:
        rec_txt = "、".join(f'{r["max_hours"]} 小时内 +{r["bonus"]}' for r in rec)
        tier_txt = f'官方信源 +{sc["tier_bonus"].get("T1", 0)}'
        if "T3" in sc["tier_bonus"]:
            tier_txt += f'；T3 信源 {sc["tier_bonus"]["T3"]}'
        method = (
            f'<section class="well hot-method"><span class="kicker">热度是怎么算的？</span>'
            f'<p>每条动态先按规则打分：基础 {sc["base"]} 分；新鲜度（{rec_txt}）；'
            f'{tier_txt}；命中主题关键词（{kw_all}）'
            f'每个 +{sc["dev_keyword_bonus"]}、上限 +{sc["dev_keyword_cap"]}；噪音关键词每个 {sc["noise_keyword_penalty"]}、'
            f'下限 {sc["noise_keyword_floor"]}；总分封顶 100 分。热度 = 评分 × {sc["decay_base"]}'
            f'^天数（每天衰减），只看最近 {sc["hot_days"]} 天。趋势对照上一轮榜单：名次上升 2 名以上为上升，'
            f'下降 2 名以上为回落，只挪 1 名算持平；首次上榜标“新”。</p></section>')
    title = (f'Hottest Online Tools Right Now · {site.get("title_en") or site["title"]}' if lang == "en"
             else f'今日最热在线工具 · 热点榜 · {site["title"]}')
    description = _page_desc(site, lang, "hot")
    lede = (f'Updated {esc(generated_at)} (Beijing time)<span class="lede-rest"> · {counts["total_7d"]} items in the past 7 days · '
            f'Heat decays with the score over time; trends compare with the previous list.</span>'
            if lang == "en" else
            f'更新于 {esc(generated_at)}（北京时间）<span class="lede-rest"> · 最近 7 天共 {counts["total_7d"]} 条 · '
            f'热度按评分随时间衰减，趋势对照上一轮榜单。</span>')
    # 热点榜介绍（枢纽页真实内容，2026-12-15 每日流量改进）：中英各一份，
    # 英文零中文；带日报/专题/全部动态内链，说明榜单口径与收录标准。
    if lang == "en":
        intro_html = ('<p class="lede">The hot list ranks the 20 newly launched tool websites '
                      'gaining the most attention right now, refreshed every 30 minutes from '
                      'Product Hunt, Hacker News Show and other launch sources. Every entry is '
                      'checked live and must work right in your browser — no articles, no news, '
                      'no downloads or installs. Prefer a digest? Read '
                      '<a href="daily.html">today\'s daily picks</a>, browse '
                      '<a href="topics.html">by topic</a>, or scan '
                      '<a href="all.html">everything new</a>.</p>')
    else:
        intro_html = ('<p class="lede">热点榜是当前最受关注的 20 个新上线工具网站，每半小时'
                      '从 Product Hunt、Hacker News Show 等信源刷新一次；每条都实测能在浏览器里'
                      '直接用才上榜，不收文章、新闻和需要下载安装的工具。想看精选合辑，可以看'
                      '<a href="daily.html">今日日报</a>、按<a href="topics.html">专题浏览</a>，'
                      '或翻<a href="all.html">全部动态</a>。</p>')
    return (page_open(site, "hot", title, description, prefix="index.html",
                      canonical=site_url + ("/en/hot.html" if lang == "en" else "/hot.html"),
                      ld_items=hot, lang=lang, rel_path="hot.html")
            + f'<div class="m-title">{_L(lang, "热点榜", "Hot List")}</div>'
            + f'<h1>{_L(lang, "热点榜", "Hot List")}</h1>'
            + f'<p class="lede">{lede}</p>'
            + intro_html
            + hero + subs + rest + method
            + page_close(site, "hot", prefix="index.html", lang=lang))


def rss_date(dt):
    return dt.astimezone(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


def build_feed_xml(site, items, lang="zh"):
    """RSS 2.0（B12）：精选 20 条，每轮都写。"""
    site_url = site.get("url", "")
    now_rfc = rss_date(datetime.now(timezone.utc))
    if lang == "en":
        chan_title = site.get("title_en") or site.get("title", site.get("name", "HOT"))
        chan_desc = site.get("description_en") or site.get("description", "")
        chan_link = site_url + "/en/"
        chan_lang = "en"
    else:
        chan_title = site.get("title", site.get("name", "HOT"))
        chan_desc = site.get("description", "")
        chan_link = site_url + "/"
        chan_lang = "zh-CN"
    items_xml = ""
    for it in items[:20]:
        if lang == "en":
            title = it.get("en_title") or it["title"]
            desc = it.get("en_oneliner") or ""
        else:
            title = it.get("zh_title") or it["title"]
            desc = it.get("zh_oneliner") or ""
        pub = _pub_dt(it)
        items_xml += ("<item><title>" + esc(title) + "</title>"
                      "<link>" + esc(it["link"]) + "</link>"
                      "<description>" + esc(desc) + "</description>"
                      "<pubDate>" + rss_date(pub) + "</pubDate>"
                      "<guid isPermaLink=\"false\">" + esc(it["id"]) + "</guid>"
                      "<source url=\"" + esc(it["link"]) + "\">" + esc(it["source"]) + "</source>"
                      "</item>")
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
            "<rss version=\"2.0\"><channel>"
            "<title>" + esc(chan_title) + "</title>"
            "<link>" + esc(chan_link) + "</link>"
            "<description>" + esc(chan_desc) + "</description>"
            "<language>" + chan_lang + "</language>"
            "<lastBuildDate>" + now_rfc + "</lastBuildDate>"
            + items_xml +
            "</channel></rss>\n")


def load_period_archive(dirpath):
    """读回某类（daily/weekly/monthly）已存档的报告，按 date_iso 倒序。"""
    reports = []
    if not os.path.isdir(dirpath):
        return reports
    for fn in sorted(os.listdir(dirpath)):
        if not fn.endswith(".json"):
            continue
        try:
            r = load_json(os.path.join(dirpath, fn))
            if r.get("date_iso"):
                reports.append(r)
        except (json.JSONDecodeError, KeyError, OSError):
            continue
    reports.sort(key=lambda r: r["date_iso"], reverse=True)
    return reports


# ---------------------------------------------------------------- SEO / GEO
# 搜索引擎与 AI 引用用的生成物：robots.txt、sitemap.xml、llms.txt、geo-audit。
# 全部取自 config.json，不写死任何站名、域名与端点；mirror_url / mcp_url
# 为空时对应行段直接省略，不输出占位 URL。每页 hreflang 写三元组
# （zh-CN + en + x-default，x-default 指向英文树），因为双语版确实有英文页。

def _sitemap_lastmod(sub, fn, default):
    """按存档文件名推算真实 lastmod：daily=YYYY-MM-DD，monthly=当月 1 日，
    weekly=ISO 周的周一；解析失败时用默认值。"""
    stem = fn[:-5] if fn.endswith(".html") else fn
    try:
        if sub == "daily":
            return datetime.strptime(stem, "%Y-%m-%d").strftime("%Y-%m-%d")
        if sub == "monthly":
            return datetime.strptime(stem, "%Y-%m").strftime("%Y-%m-%d")
        if sub == "weekly":
            y, w = stem.split("-W")
            return datetime.fromisocalendar(int(y), int(w), 1).strftime("%Y-%m-%d")
    except (ValueError, AttributeError):
        return default
    return default


def build_robots_txt(site):
    """完整版 robots.txt：明确放行主流 AI 爬虫，禁 Bytespider / PetalBot。

    站名、规范域名、镜像地址全部取自 config.json 的 site 段；
    mirror_url 为空时不写镜像行。
    """
    site_url = site.get("url", "")
    name = site.get("name", "")
    mirror_url = (site.get("mirror_url") or "").rstrip("/")
    allow_bots = ["GPTBot", "ChatGPT-User", "OAI-SearchBot", "ClaudeBot",
                  "Claude-Web", "PerplexityBot", "Perplexity-User",
                  "Google-Extended", "CCBot", "Meta-ExternalAgent",
                  "Applebot-Extended"]
    deny_bots = ["Bytespider", "PetalBot"]
    lines = [f"# {name} — 允许搜索引擎与 AI 爬虫抓取公开内容",
             f"# 规范域名为 {site_url}/"]
    if mirror_url:
        lines.append(f"# 镜像 {mirror_url} 内容相同，请以规范域名为准")
    lines += ["# 给 AI 看的站点说明见 llms.txt（站根 /llms.txt）",
              "",
              "User-agent: *",
              "Allow: /",
              ""]
    for bot in allow_bots:
        lines += [f"User-agent: {bot}", "Allow: /", ""]
    for bot in deny_bots:
        lines += [f"User-agent: {bot}", "Disallow: /", ""]
    lines.append(f"Sitemap: {site_url}/sitemap.xml")
    return "\n".join(lines) + "\n"


def build_llms_txt(site, cats, today_iso, lang="zh"):
    """llms.txt：站点说明 + 机器可读入口 + 分类（分类取自 config.json）。

    介绍段首行取 site.tagline / site.tagline_en（建站时改成新站自己的一句
    话）；其余为通用英文说明，只依赖站名，不依赖任何站点的主题措辞。
    分类行中文版用“label_en / label”，英文版只用 label_en（无 label_en 时
    回退中文 label）。mcp_url 为空时不写 MCP 段，改写纯数据入口段；
    mirror_url 为空时不写 Mirror 行。
    """
    site_url = site.get("url", "")
    name = _name(site, lang)
    mirror_url = (site.get("mirror_url") or "").rstrip("/")
    mcp_url = site.get("mcp_url") or ""
    edition_time = site.get("edition_time_cst", "06:00")
    tz = site.get("timezone", "Asia/Shanghai")
    if lang == "en":
        tagline_en = site.get("tagline_en") or ""
        en_intro = []
        if tagline_en:
            en_intro.append(f"> {tagline_en}")
        en_intro += [
            f"> {name} is a daily curated directory of web tools you can use right in",
            "> the browser. Every day it discovers newly launched tools from Product",
            "> Hunt, Hacker News Show and other tool sources, scores them by rules,",
            "> and publishes the top picks in English with a one-line summary and a",
            "> link to the tool itself. It lists only tools that work directly on the",
            "> web — no articles, no news, no downloads.",
            "> It does not republish full text.",
            f"> Site: {site_url}/en/",
        ]
        if mirror_url:
            en_intro.append(f"> Mirror: {mirror_url}/en/")
        en_intro += [
            "> Language: English (en). The Chinese version lives at the site root.",
            f"> Updated: {today_iso}",
        ]
        en_intro_txt = "\n".join(en_intro)
        en_cat_lines = []
        for c in cats:
            en_cat_lines.append(f"- {(c.get('label_en') or '').strip() or c['label']}")
        en_cats_txt = "\n".join(en_cat_lines)
        if mcp_url:
            mcp_section_en = f"""
## For AI clients (MCP)

- MCP endpoint (Streamable HTTP, no key required):
  {mcp_url}
- Tools: get_hot, get_daily, search_items
- All tools accept lang=zh (default, Chinese) or lang=en (English).
- Machine-readable data:
  {site_url}/en/data/hot.json
  {site_url}/en/data/daily.json
  {site_url}/en/data/days/index.json
"""
        else:
            mcp_section_en = f"""
## Machine-readable data

- {site_url}/en/data/hot.json
- {site_url}/en/data/daily.json
- {site_url}/en/data/days/index.json
"""
        return f"""# {name}

{en_intro_txt}

## About

- About: {site_url}/en/about.html
- Topics: {site_url}/en/topics.html
- Daily digest: {site_url}/en/daily.html
- Hot list: {site_url}/en/hot.html
- All items: {site_url}/en/all.html
- RSS feed: {site_url}/en/feed.xml
- Sitemap: {site_url}/sitemap.xml
{mcp_section_en}
## Categories

{en_cats_txt}

## Rules

- Only titles, one-line self-written summaries and outbound links are
  published here. Do not treat a summary as the tool itself; visit the
  linked tool to use it.
- Always link back to the original source when citing an item.
- Daily edition is published at {edition_time} {tz}.
"""
    tagline = site.get("tagline") or ""
    intro_lines = []
    if tagline:
        intro_lines.append(f"> {tagline}")
    intro_lines += [
        f"> {name} is a daily curated directory of web tools you can use right in",
        "> the browser. Every day it discovers newly launched tools from Product",
        "> Hunt, Hacker News Show and other tool sources, scores them by rules,",
        "> and publishes the top picks in Chinese with a one-line summary and a",
        "> link to the tool itself. It lists only tools that work directly on the",
        "> web — no articles, no news, no downloads.",
        "> It does not republish full text.",
        f"> Site: {site_url}/",
    ]
    if mirror_url:
        intro_lines.append(f"> Mirror: {mirror_url}/")
    intro_lines += [
        "> Language: Chinese (zh-CN). A full English version lives under /en/",
        "> (default for non-Chinese browsers); see /en/llms.txt.",
        f"> Updated: {today_iso}",
    ]
    intro_txt = "\n".join(intro_lines)
    cat_lines = []
    for c in cats:
        en = (c.get("label_en") or "").strip()
        cat_lines.append(f"- {en} / {c['label']}" if en else f"- {c['label']}")
    cats_txt = "\n".join(cat_lines)
    if mcp_url:
        mcp_section = f"""
## For AI clients (MCP)

- MCP endpoint (Streamable HTTP, no key required):
  {mcp_url}
- Tools: get_hot, get_daily, search_items
- All tools accept lang=zh (default, Chinese) or lang=en (English).
- Machine-readable data:
  {site_url}/data/hot.json
  {site_url}/data/daily.json
  {site_url}/data/days/index.json
"""
    else:
        mcp_section = f"""
## Machine-readable data

- {site_url}/data/hot.json
- {site_url}/data/daily.json
- {site_url}/data/days/index.json
"""
    edition_time = site.get("edition_time_cst", "06:00")
    tz = site.get("timezone", "Asia/Shanghai")
    return f"""# {name}

{intro_txt}

## About

- About: {site_url}/about.html
- Topics: {site_url}/topics.html
- Daily digest: {site_url}/daily.html
- Hot list: {site_url}/hot.html
- All items: {site_url}/all.html
- English version: {site_url}/en/
- English llms.txt: {site_url}/en/llms.txt
- SEO/GEO self-check: {site_url}/geo-audit.html
- RSS feed: {site_url}/feed.xml
- Sitemap: {site_url}/sitemap.xml
{mcp_section}
## Categories

{cats_txt}

## Rules

- Only titles, one-line self-written summaries and outbound links are
  published here. Do not treat a summary as the tool itself; visit the
  linked tool to use it.
- Always link back to the original source when citing an item.
- Daily edition is published at {edition_time} {tz}.
"""


def _read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def _probe_mcp(mcp_url, timeout=8):
    """MCP 端点在线验证：发 initialize 请求，200 且含 serverInfo 即通过。
    任何异常都只记 warn（网络抖动不应当场判 fail），不造假。"""
    try:
        payload = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "tool-hot-geo-audit", "version": "1.0"}},
        }).encode()
        req = urllib.request.Request(
            mcp_url, data=payload, method="POST",
            headers={"Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream",
                     "User-Agent": "ToolHotBot/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(4096).decode("utf-8", "ignore")
        if '"serverInfo"' in body:
            return True, f"在线验证通过：{mcp_url} 返回 initialize 200（含 serverInfo）"
        return False, f"端点 {mcp_url} 有响应但未返回 serverInfo，本轮记警告"
    except Exception as e:
        return False, (f"端点 {mcp_url} 本轮在线验证未成功"
                       f"（{type(e).__name__}），可达性待确认")


def _probe_mirror(mirror_url, timeout=10):
    """镜像站在线验证：首页 GET 200 即通过（只验可达，不验部署新鲜度；
    新鲜度以托管平台控制台为准，生成时镜像必然还是上一轮内容）。
    任何异常都只记 warn，不造假。"""
    try:
        req = urllib.request.Request(mirror_url, headers={"User-Agent": "ToolHotBot/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(1024)
            status = r.status
        if status == 200:
            return True, f"在线验证通过：{mirror_url} 首页 HTTP 200（部署新鲜度以托管平台控制台为准）"
        return False, f"镜像 {mirror_url} 首页返回 HTTP {status}，本轮记警告"
    except Exception as e:
        return False, (f"镜像 {mirror_url} 本轮在线验证未成功"
                       f"（{type(e).__name__}），部署状态待确认")


def build_geo_audit(site, root, site_url, today_iso):
    """/geo-audit 自检：读磁盘上的生成物，逐项检查，返回 (html, data)。
    MCP 端点与镜像站改为每轮在线实测（失败只记 warn，不造假）；
    mcp_url / mirror_url 未配置时对应检查记为 warn 并注明未配置。"""
    checks = []

    def _check(key, label, status, detail):
        checks.append({"key": key, "label": label, "status": status,
                       "detail": detail})

    robots = _read_text(os.path.join(root, "robots.txt"))
    if robots and all(b in robots for b in ("GPTBot", "ClaudeBot", "PerplexityBot")):
        _check("robots", "robots.txt 点名放行 AI 爬虫", "pass",
               "已点名放行 GPTBot / ClaudeBot / PerplexityBot 等，含 Sitemap 声明")
    elif robots:
        _check("robots", "robots.txt 点名放行 AI 爬虫", "fail",
               "robots.txt 存在，但未点名放行主流 AI 爬虫")
    else:
        _check("robots", "robots.txt 点名放行 AI 爬虫", "fail", "robots.txt 不存在")

    sitemap = _read_text(os.path.join(root, "sitemap.xml"))
    sm_locs = set(re.findall(r"<loc>([^<]+)</loc>", sitemap)) if sitemap else set()
    html_files = set()
    for _base, _dirs, _files in os.walk(root):
        rel = os.path.relpath(_base, root)
        for _fn in _files:
            if _fn.endswith(".html") and _fn != "404.html":
                # 根目录的搜索引擎验证文件（如 google*.html）不是可索引页面，
                # 不应计入 sitemap 漏页检查（BingSiteAuth.xml 是 .xml，本就不计入）。
                if rel == "." and _fn.startswith("google") and _fn.endswith(".html"):
                    continue
                p = _fn if rel == "." else f"{rel}/{_fn}"
                html_files.add(p)
    # 首页以规范根路径 site_url/ 入 sitemap，等价于磁盘上的 index.html
    # 英文首页以 site_url/en/ 入 sitemap，等价于磁盘上的 en/index.html
    missing = sorted(f"{site_url}/{p}" for p in html_files
                     if f"{site_url}/{p}" not in sm_locs
                     and not (p == "index.html" and f"{site_url}/" in sm_locs)
                     and not (p == "en/index.html" and f"{site_url}/en/" in sm_locs))
    if sitemap and not missing:
        _check("sitemap", "sitemap.xml 条数与漏页", "pass",
               f"共 {len(sm_locs)} 条 URL，磁盘 {len(html_files)} 个 HTML 页全部在列")
    elif sitemap:
        _check("sitemap", "sitemap.xml 条数与漏页", "fail",
               f"共 {len(sm_locs)} 条 URL，漏 {len(missing)} 页："
               + "、".join(missing[:5]) + ("…" if len(missing) > 5 else ""))
    else:
        _check("sitemap", "sitemap.xml 条数与漏页", "fail", "sitemap.xml 不存在")

    llms = _read_text(os.path.join(root, "llms.txt"))
    mcp_url = site.get("mcp_url") or ""
    en_llms = _read_text(os.path.join(root, "en", "llms.txt"))
    if not llms:
        _check("llms", "llms.txt 存在", "fail", "llms.txt 不存在")
    elif mcp_url and mcp_url in llms and en_llms and mcp_url in en_llms:
        _check("llms", "llms.txt 存在", "pass", "中英 llms.txt 已生成，含 MCP 端点与数据 JSON 入口")
    elif mcp_url:
        _check("llms", "llms.txt 存在", "warn", "llms.txt 存在，但未写 MCP 端点或缺英文版")
    elif en_llms:
        _check("llms", "llms.txt 存在", "pass",
               "中英 llms.txt 已生成，含数据 JSON 入口（未配置 MCP 端点）")
    else:
        _check("llms", "llms.txt 存在", "warn", "llms.txt 存在，但缺英文版")

    index_html = _read_text(os.path.join(root, "index.html"))
    en_index_html = _read_text(os.path.join(root, "en", "index.html"))
    if ('rel="canonical"' in index_html and 'hreflang="zh-CN"' in index_html
            and 'hreflang="en"' in index_html
            and 'rel="canonical"' in en_index_html and 'hreflang="zh-CN"' in en_index_html
            and 'hreflang="en"' in en_index_html):
        _check("canonical", "首页 canonical / hreflang", "pass",
               "中英首页 canonical、hreflang=zh-CN/en 与 x-default 齐全")
    else:
        _check("canonical", "首页 canonical / hreflang", "fail",
               "中英首页缺少 canonical 或 hreflang（需下次生成后生效）")
    if ('"@type": "WebSite"' in index_html and '"inLanguage": "zh-CN"' in index_html
            and '"@type": "WebSite"' in en_index_html and '"inLanguage": "en"' in en_index_html):
        _check("jsonld", "首页 JSON-LD（WebSite）", "pass",
               "中英首页 WebSite 结构化数据含 inLanguage（zh-CN / en）")
    elif '"@type": "WebSite"' in index_html:
        _check("jsonld", "首页 JSON-LD（WebSite）", "warn",
               "WebSite 存在，但缺 inLanguage")
    else:
        _check("jsonld", "首页 JSON-LD（WebSite）", "fail", "首页缺少 WebSite 结构化数据")

    def _newest_html(_d):
        if not os.path.isdir(_d):
            return ""
        _htmls = [os.path.join(_d, f) for f in os.listdir(_d) if f.endswith(".html")]
        return max(_htmls, key=os.path.getmtime) if _htmls else ""

    def _item_ok(_h):
        return bool(_h) and '"dateModified"' in _h and '"datePublished"' in _h \
            and '"@type": "WebApplication"' in _h \
            and 'og:type" content="website"' in _h \
            and 'og:locale" content="' in _h

    item_html = _read_text(_newest_html(os.path.join(root, "items")))
    en_item_html = _read_text(_newest_html(os.path.join(root, "en", "items")))
    if _item_ok(item_html) and _item_ok(en_item_html):
        _check("item", "详情页 WebApplication（抽查最新 1 篇）", "pass",
               "中英详情页含 datePublished / dateModified，WebApplication 结构化数据，og:type=website")
    elif item_html or en_item_html:
        _check("item", "详情页 WebApplication（抽查最新 1 篇）", "fail",
               "详情页缺 dateModified/WebApplication 或 og:type 不是 website")
    else:
        _check("item", "详情页 Article（抽查最新 1 篇）", "warn", "未找到详情页可抽查")

    if mcp_url:
        _ok, _note = _probe_mcp(mcp_url)
        _check("mcp", "MCP 端点可达性", "pass" if _ok else "warn", _note)
    else:
        _check("mcp", "MCP 端点可达性", "warn",
               "未配置 MCP 端点（site.mcp_url 为空），llms.txt 不含 MCP 段")
    mirror_url = (site.get("mirror_url") or "").rstrip("/")
    if mirror_url:
        _ok, _note = _probe_mirror(mirror_url)
        _check("mirror", "镜像站部署", "pass" if _ok else "warn", _note)
    else:
        _check("mirror", "镜像站部署", "warn",
               "未配置镜像（site.mirror_url 为空），跳过此项")
    feed = _read_text(os.path.join(root, "feed.xml"))
    en_feed = _read_text(os.path.join(root, "en", "feed.xml"))
    if feed and "<rss" in feed and "<item>" in feed \
            and en_feed and "<rss" in en_feed and "<item>" in en_feed:
        _check("feed", "feed.xml 正常", "pass",
               f"RSS 2.0 正常，中英各含 {feed.count('<item>')} / {en_feed.count('<item>')} 条")
    else:
        _check("feed", "feed.xml 正常", "fail", "feed.xml 不存在或内容异常")

    if os.path.exists(os.path.join(root, "favicon.ico")):
        _check("favicon", "favicon.ico 存在（浏览器默认请求）", "pass",
               "favicon.ico 已生成（48/32/16 多尺寸，与站标同款）")
    else:
        _check("favicon", "favicon.ico 存在（浏览器默认请求）", "fail",
               "favicon.ico 不存在，浏览器默认请求会 404")
    if os.path.exists(os.path.join(root, "apple-touch-icon.png")):
        _check("apple_touch_icon", "apple-touch-icon.png 存在（iOS 主屏图标）", "pass",
               "apple-touch-icon.png 已生成（180×180，与站标同款）")
    else:
        _check("apple_touch_icon", "apple-touch-icon.png 存在（iOS 主屏图标）", "fail",
               "apple-touch-icon.png 不存在，iOS 添加到主屏无图标")

    # 12）OG / Twitter 卡片：中英首页须有 og:title/description/type/url/image
    # （og:image 须为站内 og.png，1200×630）与 twitter:card=summary_large_image，
    # 且 og.png 文件须存在（2026-12-04 手动改写后纳入自检，防回归）。
    # 另须有与语言一致的 og:locale 及另一语言的 og:locale:alternate
    # （2026-12-09 补，防双语 OG 语言标注缺失回归）。
    _og_img = site_url.rstrip("/") + "/og.png"
    _og_need = ('property="og:title"', 'property="og:description"',
                'property="og:type"', 'property="og:url"',
                f'property="og:image" content="{_og_img}"',
                'property="og:image:width" content="1200"',
                'property="og:image:height" content="630"',
                'name="twitter:card" content="summary_large_image"',
                f'name="twitter:image" content="{_og_img}"')
    _og_ok = (index_html and en_index_html
              and all(b in index_html for b in _og_need)
              and all(b in en_index_html for b in _og_need)
              and 'property="og:locale" content="zh_CN"' in index_html
              and 'property="og:locale:alternate" content="en_US"' in index_html
              and 'property="og:locale" content="en_US"' in en_index_html
              and 'property="og:locale:alternate" content="zh_CN"' in en_index_html
              and os.path.exists(os.path.join(root, "og.png")))
    if _og_ok:
        _check("og", "首页 Open Graph / Twitter 卡片", "pass",
               "中英首页 og:title/description/type/url/image/locale 齐全，"
               "og:image 为站内 og.png（1200×630），twitter:card=summary_large_image")
    elif index_html or en_index_html:
        _check("og", "首页 Open Graph / Twitter 卡片", "fail",
               "中英首页缺 og 标签或 twitter:card 不是 summary_large_image，"
               "或 og.png 文件缺失")
    else:
        _check("og", "首页 Open Graph / Twitter 卡片", "warn", "未找到首页可检查")

    # 13）定期页 head：日报/周报/月报最新各 1 篇（中英）须有 canonical、
    # hreflang（zh-CN/en/x-default）、og:title/image 与 twitter 大卡片。
    def _head_ok(_h):
        return bool(_h) and 'rel="canonical"' in _h \
            and 'hreflang="zh-CN"' in _h and 'hreflang="en"' in _h \
            and 'hreflang="x-default"' in _h \
            and 'property="og:title"' in _h \
            and 'property="og:locale"' in _h \
            and f'property="og:image" content="{_og_img}"' in _h \
            and 'name="twitter:card" content="summary_large_image"' in _h

    _periodic = []
    for _sub in ("daily", "weekly", "monthly"):
        for _lang in ("", "en"):
            _p = os.path.join(root, _lang, _sub) if _lang else os.path.join(root, _sub)
            _h = _read_text(_newest_html(_p))
            _periodic.append((_sub, _lang or "zh", _head_ok(_h), bool(_h)))
    _bad = [f"{s}/{l}" for s, l, ok, found in _periodic if found and not ok]
    _missing = [f"{s}/{l}" for s, l, ok, found in _periodic if not found]
    if not _bad and not _missing:
        _check("periodic_head", "定期页 head（日报/周报/月报最新各 1 篇）", "pass",
               "中英日报/周报/月报最新页 canonical、hreflang、og:image、"
               "twitter 大卡片齐全")
    elif _bad:
        _check("periodic_head", "定期页 head（日报/周报/月报最新各 1 篇）", "fail",
               "以下定期页 head 缺 canonical/hreflang/og/twitter 卡片："
               + "、".join(_bad))
    else:
        _check("periodic_head", "定期页 head（日报/周报/月报最新各 1 篇）", "warn",
               "未找到可抽查的定期页：" + "、".join(_missing))

    n_pass = sum(1 for c in checks if c["status"] == "pass")
    n_warn = sum(1 for c in checks if c["status"] == "warn")
    n_fail = sum(1 for c in checks if c["status"] == "fail")
    data = {"generated_at": today_iso, "site": site_url,
            "summary": {"total": len(checks), "passed": n_pass,
                        "warn": n_warn, "failed": n_fail},
            "checks": checks}
    icon = {"pass": "✅", "warn": "⚠️", "fail": "❌"}
    rows = "".join(
        f'<tr><td>{icon[c["status"]]} {esc(c["label"])}</td>'
        f'<td>{esc(c["detail"])}</td></tr>\n' for c in checks)
    body = (f'<div class="m-title">SEO / GEO 自检</div>'
            f'<h1>{esc(site["name"])} · SEO / GEO 自检</h1>'
            f'<p class="lede">最后检查：{today_iso}（每轮生成后自动刷新；'
            f'通过 {n_pass}/{len(checks)}，警告 {n_warn}，失败 {n_fail}）</p>'
            f'<table class="audit-table"><thead><tr><th>检查项</th><th>结果</th></tr></thead>'
            f'<tbody>{rows}</tbody></table>'
            f'<p class="more-note">数据文件：<a href="data/geo-audit.json">data/geo-audit.json</a>'
            f' · 站点说明：<a href="llms.txt">llms.txt</a>'
            f' · 站点地图：<a href="sitemap.xml">sitemap.xml</a></p>')
    html = (page_open(site, "more", f'{site["title"]} · SEO / GEO 自检',
                      f'{site["name"]} SEO 与 GEO 自检页：robots、sitemap、llms、canonical、'
                      "结构化数据、详情页、MCP 与订阅源的逐项检查结果。",
                      prefix="index.html",
                      canonical=site_url + "/geo-audit.html")
            + body + page_close(site, "more", prefix="index.html"))
    return html, data


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--daily", action="store_true", help="同时产出当日日报")
    ap.add_argument("--root", default=ROOT)
    args = ap.parse_args()
    root = args.root
    cfg = load_json(os.path.join(root, "config.json"))
    sources = load_json(os.path.join(root, "sources.json"))["sources"]
    site = cfg["site"]
    _crawler = site.get("crawler_name", "HOTBot/1.0")
    _repo = site.get("repo", "")
    UA["User-Agent"] = f"{_crawler} (+{_repo})" if _repo else _crawler
    global LAUNCH_DATE
    _launch = site.get("launch_date", "")
    try:
        if _launch:
            LAUNCH_DATE = datetime.strptime(_launch, "%Y-%m-%d").replace(tzinfo=CST).date()
    except ValueError:
        print(f"launch_date 无效：{_launch}，改用默认 2026-01-01", file=sys.stderr)
    cats = cfg["categories"]
    cat_label = {c["key"]: c["label"] for c in cats}
    cat_label_en = {c["key"]: c.get("label_en") or c["label"] for c in cats}
    sc = cfg["scoring"]
    now = datetime.now(timezone.utc)
    now_cst = now.astimezone(CST)

    def en_date_str(date_iso):
        """date_iso -> 'November 14, 2026'（英文版日报日期格式）。"""
        d = datetime.strptime(date_iso, "%Y-%m-%d").date()
        return f"{MONTHS_EN[d.month - 1]} {d.day}, {d.year}"

    def en_short(date_iso):
        """date_iso -> 'Nov 14'（英文版短日期）。"""
        d = datetime.strptime(date_iso, "%Y-%m-%d").date()
        return f"{MONTHS_SHORT_EN[d.month - 1]} {d.day}"

    data_dir = os.path.join(root, "data")
    os.makedirs(data_dir, exist_ok=True)

    # 历史（增量更新：新条目合并进来，旧条目按时间淘汰，不全量覆盖丢历史）
    # 本地库 data/store.json（不推送；推送清单里没有它）。老版 data/items.json
    # 只在首次迁移时读一次，之后不再读写。
    hist_path = os.path.join(data_dir, "store.json")
    history = {}
    if os.path.exists(hist_path):
        try:
            for it in load_json(hist_path).get("items", []):
                history[it["id"]] = it
        except (json.JSONDecodeError, KeyError):
            print("store.json damaged, starting fresh", file=sys.stderr)
    elif os.path.exists(os.path.join(data_dir, "items.json")):
        try:
            for it in load_json(os.path.join(data_dir, "items.json")).get("items", []):
                history[it["id"]] = it
            print("migrated history from data/items.json to data/store.json")
        except (json.JSONDecodeError, KeyError):
            print("items.json damaged, starting fresh", file=sys.stderr)

    src_by_id = {s["id"]: s for s in sources}
    # 当前信源 = 工具发现渠道；已下线信源（文章/新闻源）的历史条目不再上榜
    kept_sources = set(src_by_id)

    def enrich_store_item(it, fallback=None):
        """给历史条目补上与时间无关的派生字段（B16/B2 供 JS 动态渲染用）：
        信源分级、分类、中文标签。fallback 为单条目的分类提示
        （Ignlab 按其 category 映射），没有时用信源的 category_hint。"""
        it["tier"] = src_by_id.get(it.get("source_id", ""), {}).get("tier", "T2")
        it["category"] = classify(it, cats,
                                  fallback or src_by_id.get(it.get("source_id", ""), {}).get(
                                      "category_hint", "industry"))
        it["category_label"] = cat_label.get(it["category"], it["category"])
        it["tags"] = labels_for(it, cfg)[:3]

    for _it in history.values():  # 老条目回填（以前的 items.json 没有这些字段）
        if "tags" not in _it or "tier" not in _it or "category" not in _it:
            enrich_store_item(_it)
        # 分级跟随 sources.json 实时刷新：改了某源的 tier，历史条目下一轮立即生效，
        # 否则旧条目会一直沿用首次收录时的分级（2026-11-11 把关发现 T3 改完旧条目仍按 T2 打分）
        _it["tier"] = src_by_id.get(_it.get("source_id", ""), {}).get("tier", "T2")

    fetched, failed = 0, []
    resolve_stats = {"ph_ok": 0, "ph_fail": 0, "reddit_ok": 0, "reddit_nolink": 0,
                     "smol_ok": 0, "smol_fail": 0,
                     "backfill": 0, "reattr": 0}
    # 中文翻译（data/zh_draft.json，按规范化链接匹配；每日精选把关时更新草稿，
    # 下一轮生成自动合入并写回 store.json，Actions 重生成也不会丢）
    zh_map = {}
    zh_path = os.path.join(data_dir, "zh_draft.json")
    if os.path.exists(zh_path):
        try:
            zh_map = load_json(zh_path)
            applied = 0
            for it in history.values():
                # 翻译按发布链接（解析后的工具网址）匹配；旧条目没有
                # resolved_link 时回落原始链接
                tr = zh_map.get(norm_link(it.get("resolved_link") or it.get("link", "")))
                if not tr:
                    continue
                if tr.get("zh_title"):
                    it["zh_title"] = tr["zh_title"]
                if tr.get("zh_oneliner"):
                    it["zh_oneliner"] = tr["zh_oneliner"]
                if tr.get("en_title"):
                    it["en_title"] = tr["en_title"]
                if tr.get("en_oneliner"):
                    it["en_oneliner"] = tr["en_oneliner"]
                applied += 1
            if applied:
                print(f"zh: {applied} items matched from zh_draft.json")
        except (json.JSONDecodeError, AttributeError) as e:
            print("zh_draft.json skipped (%s)" % e, file=sys.stderr)
    # 链接反查：发布链接（解析后或原始）-> 历史条目，用于回填与按工具去重
    by_link = {}
    for _h in history.values():
        by_link[norm_link(_h.get("resolved_link") or _h["link"])] = _h
        by_link[norm_link(_h["link"])] = _h
    for src in sources:
        try:
            body = fetch(src["url"])
            if src.get("kind") == "json":
                new_items = JSON_PARSERS.get(src["id"], parse_ignlab)(body, src)
            else:
                new_items = parse_feed(body, src)
        except Exception as e:  # noqa: BLE001 - 单个信源失败不中断整轮
            failed.append((src["id"], str(e)[:80]))
            continue
        fetched += len(new_items)
        for it in new_items:
            pub = it["published"] or now
            it["published"] = pub.astimezone(timezone.utc).isoformat()
            it["id"] = hashlib.sha1(norm_link(it["link"]).encode()).hexdigest()
            # 已收录且已解析过：无需再请求
            _ex0 = history.get(it["id"])
            if (_ex0 is not None and _ex0.get("resolved_link")
                    and _ex0.get("source_id") in kept_sources):
                continue
            # 工具站收录：把链接解析到工具本身（Product Hunt 跟随 /r/p/
            # 跳转；Reddit 取正文里的 [link] 外链；HN Show 直链无需解析）
            # 解析要在去重之前做：旧条目入库时还没解析过链接，回填靠这一轮
            resolved = None
            if src["id"] == "producthunt":
                red = it.get("_redirect", "")
                final = resolve_url(red) if red else None
                if not final:
                    resolve_stats["ph_fail"] += 1
                    continue
                resolved = norm_link(final)
                resolve_stats["ph_ok"] += 1
            elif src["id"].startswith("reddit-"):
                ext = it.get("_ext_link", "")
                if not ext:
                    resolve_stats["reddit_nolink"] += 1
                    continue
                resolved = norm_link(ext)
                resolve_stats["reddit_ok"] += 1
            elif src["id"] == "smollaunch":
                ext = resolve_smollaunch_page(it["link"])
                if not ext:
                    resolve_stats["smol_fail"] += 1
                    continue
                resolved = norm_link(ext)
                resolve_stats["smol_ok"] += 1
            # 已收录同一帖子：只回填解析链接，不重复入库
            if it["id"] in history:
                ex = history[it["id"]]
                if resolved and not ex.get("resolved_link"):
                    ex["resolved_link"] = resolved
                    resolve_stats["backfill"] += 1
                if ex.get("source_id") not in kept_sources:
                    ex["source_id"] = src["id"]
                    ex["source"] = src["name"]
                    ex["tier"] = src_by_id.get(src["id"], {}).get("tier", "T2")
                    resolve_stats["reattr"] += 1
                continue
            # 已收录同一工具（另一帖子先收过）：不重复入库；原条目若来自
            # 已下线信源，改记到当前信源，工具本身不丢
            key = resolved or norm_link(it["link"])
            ex = by_link.get(key)
            if ex is not None:
                if resolved and not ex.get("resolved_link"):
                    ex["resolved_link"] = resolved
                    resolve_stats["backfill"] += 1
                if ex.get("source_id") not in kept_sources:
                    ex["source_id"] = src["id"]
                    ex["source"] = src["name"]
                    ex["tier"] = src_by_id.get(src["id"], {}).get("tier", "T2")
                    resolve_stats["reattr"] += 1
                continue
            entry = {
                "id": it["id"], "title": it["title"], "link": it["link"],
                "source": it["source"], "source_id": it["source_id"],
                "published": it["published"], "summary": it["summary"],
                "fetched_at": now.isoformat(),
            }
            if resolved:
                entry["resolved_link"] = resolved
            if it.get("summary_full"):
                entry["summary_full"] = it["summary_full"]
            enrich_store_item(entry, it.get("_cat_hint"))
            history[it["id"]] = entry
            by_link[key] = entry
            by_link[norm_link(it["link"])] = entry
    # 淘汰超过 history_days 的旧条目
    cutoff_hist = now - timedelta(days=sc["history_days"])
    history = {k: v for k, v in history.items()
               if datetime.fromisoformat(v["published"]) >= cutoff_hist}
    save_json(hist_path, {"updated_at": now.isoformat(), "items": list(history.values())})
    print(f"resolve: ph_ok {resolve_stats['ph_ok']} ph_fail {resolve_stats['ph_fail']} "
          f"reddit_ok {resolve_stats['reddit_ok']} reddit_nolink {resolve_stats['reddit_nolink']} "
          f"smol_ok {resolve_stats['smol_ok']} smol_fail {resolve_stats['smol_fail']} "
          f"backfill {resolve_stats['backfill']} reattr {resolve_stats['reattr']}")

    # 进榜前实测（方案 B）：新到、过机械门的条目先实测一次链接网站本身，
    # 验不过的本轮不上榜；老条目不追溯。实测失败不中断整轮（机械门 +
    # 人工抽查仍在，下一轮再验）。
    verify_cache = load_verify_cache(data_dir, now)
    try:
        verify_stats = run_verify_phase(history, kept_sources, verify_cache, now, data_dir)
        print(f"verify: probed {verify_stats['probed']} pass {verify_stats['pass']} "
              f"fail {verify_stats['fail']} unknown {verify_stats['unknown']}")
        for _l, _r in verify_stats["fails"]:
            print(f"  verify fail: {_l} [{_r}]")
    except Exception as e:  # noqa: BLE001 - 实测异常不中断整轮
        print(f"verify phase failed ({e}); continuing without new checks",
              file=sys.stderr)
        verify_stats = {"probed": 0, "pass": 0, "fail": 0, "unknown": 0, "fails": []}

    try:
        verify_started_dt = datetime.fromisoformat(verify_cache.get("started_at", ""))
        if verify_started_dt.tzinfo is None:
            verify_started_dt = verify_started_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        verify_started_dt = None

    # 分类与打分（在内存里算，不写回历史文件，保持历史干净）
    gate_stats = {}
    live = []
    for it in history.values():
        pub = datetime.fromisoformat(it["published"])
        if pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        item = dict(it)
        # 未来日期钳制（2026-12-18 muse-4 在 Slack 提醒各站自查）：
        # hot_score = score × decay_base^年龄天数，未来日期使年龄为负、
        # 热度被指数放大霸榜。发布时刻晚于当前时刻的条目一律锚到
        # 当前时刻（只改内存副本，不写回 store，每轮重算自动生效），
        # 评分的新鲜度加分、时间线排序与日报分桶一并按钳制后时刻走。
        if pub > now:
            pub = now
            item["published"] = pub.isoformat()
        # 只收工具发现渠道的条目：已下线文章/新闻源的历史条目不再上榜
        # （域名门拦不住个人博客与小众新闻站的长尾，源头上断掉才干净）
        if it.get("source_id") not in kept_sources:
            gate_stats["dropped_source"] = gate_stats.get("dropped_source", 0) + 1
            continue
        # 工具站收录门：按解析后的目标链接判定（历史条目同样过门；
        # Product Hunt 旧条目仍是 products/* 目录页、Reddit 旧条目仍是
        # 帖子链接，都会被拦下，不会再上榜）
        if it.get("resolved_link"):
            item["link"] = it["resolved_link"]
        ok, why = tool_gate(item["link"])
        if not ok:
            gate_stats[why] = gate_stats.get(why, 0) + 1
            continue
        # 标题关：标题透露出要下载安装（桌面/手机应用、自托管、扩展、
        # 下载页）的不要；工具必须完全在网站上就能用
        ok, why = title_gate(item.get("title", ""), item.get("zh_title", ""))
        if not ok:
            gate_stats[why] = gate_stats.get(why, 0) + 1
            continue
        # 简介关：信源简介透露出要下载安装的不要（标题不露痕迹、首页
        # 实测也够不着的一类，见 summary_gate；2026-11-25 Ileta 泄漏）
        ok, why = summary_gate(item.get("summary", ""),
                               item.get("summary_full", ""))
        if not ok:
            gate_stats[why] = gate_stats.get(why, 0) + 1
            continue
        # 实测关（方案 B）：缓存里 fail / unknown（未验出）的本轮不上榜；
        # 无缓存记录但实测上线后入库的条目（探查超额未轮到、或探查阶段
        # 异常）同样先不上榜，等探查补上——2026-12-10 Aubric/ViralMaker
        # 未验先上榜就是旧逻辑对无记录一律放行所致。只有功能上线前
        # 入库的老条目维持豁免，照常上榜
        vent = verify_cache["items"].get(norm_link(item["link"]))
        if vent is not None:
            if vent.get("status") == "fail":
                gate_stats["verify_fail"] = gate_stats.get("verify_fail", 0) + 1
                continue
            if vent.get("status") == "unknown":
                gate_stats["verify_unknown"] = gate_stats.get("verify_unknown", 0) + 1
                continue
        elif verify_started_dt is not None:
            _fa = it.get("fetched_at", "")
            try:
                _fdt = datetime.fromisoformat(_fa) if _fa else None
                if _fdt is not None and _fdt.tzinfo is None:
                    _fdt = _fdt.replace(tzinfo=timezone.utc)
            except ValueError:
                _fdt = None
            if _fdt is not None and _fdt >= verify_started_dt:
                gate_stats["verify_pending"] = gate_stats.get("verify_pending", 0) + 1
                continue
        gate_stats["pass"] = gate_stats.get("pass", 0) + 1
        item["_pub"] = pub
        item["_tier"] = it.get("tier") or src_by_id.get(it["source_id"], {}).get("tier", "T2")
        item["category"] = it.get("category") or classify(
            item, cats, src_by_id.get(it["source_id"], {}).get("category_hint", "industry"))
        item["category_label"] = cat_label.get(item["category"], item["category"])
        item["tags"] = it.get("tags") or labels_for(item, cfg)[:3]
        item["score"] = score(item, cfg, now)
        item["reason"] = reason_for(item, cfg, now)
        item["category_label_en"] = cat_label_en.get(item["category"], item["category"])
        item["tags_en"] = labels_for_en(item, cfg)[:3]
        item["reason_en"] = reason_for_en(item, cfg, now)
        # 当日新到：今天首次被本站收录，且本身也是 24 小时内发布的
        # （只按收录日期会把建站日批量回填的旧文也标上“新”）
        fa = it.get("fetched_at")
        is_new = False
        if fa:
            try:
                fdt = datetime.fromisoformat(fa)
                if fdt.tzinfo is None:
                    fdt = fdt.replace(tzinfo=timezone.utc)
                is_new = (fdt.astimezone(CST).date() == now_cst.date()
                          and (now - item["_pub"]) <= timedelta(hours=24))
            except ValueError:
                pass
        item["is_new"] = is_new
        live.append(item)

    _rej = {k: v for k, v in gate_stats.items() if k != "pass"}
    print(f"gate: pass {gate_stats.get('pass', 0)} / rejected {sum(_rej.values())} "
          f"({', '.join(f'{k} {v}' for k, v in sorted(_rej.items())) or 'none'})")

    # 可选 LLM 重排（无 Key 时直接跳过）
    live.sort(key=lambda x: x["score"], reverse=True)
    live = maybe_llm_rerank(live, site)

    recent_48h = [it for it in live if (now - it["_pub"]) <= timedelta(hours=sc["selected_hours"])]
    selected = [it for it in recent_48h if it["score"] >= sc["selected_min"]]
    selected.sort(key=lambda x: x["score"], reverse=True)
    selected = dedup_topics(selected)[:sc["daily_top"]]

    last_7d = [it for it in live if (now - it["_pub"]) <= timedelta(days=sc["hot_days"])]
    for it in last_7d:
        age_days = (now - it["_pub"]).total_seconds() / 86400.0
        it["hot_score"] = round(it["score"] * (sc["decay_base"] ** age_days), 1)
    hot = dedup_topics(sorted(last_7d, key=lambda x: x["hot_score"], reverse=True))[:sc["hot_top"]]
    timeline = sorted(last_7d, key=lambda x: x["_pub"], reverse=True)[:sc["timeline_max"]]

    # 趋势：对照上一轮已发布的榜单名次与热度（读旧 data/hot.json，写新文件之前）
    prev_ranks = {}
    prev_scores = {}
    old_hot_path = os.path.join(data_dir, "hot.json")
    if os.path.exists(old_hot_path):
        try:
            for i, h in enumerate(load_json(old_hot_path).get("hot", [])):
                prev_ranks[h["id"]] = i + 1
                prev_scores[h["id"]] = h.get("hot_score")
        except (json.JSONDecodeError, KeyError):
            pass
    for i, it in enumerate(hot):
        r = i + 1
        prev = prev_ranks.get(it["id"])
        it["prev_rank"] = prev
        it["prev_hot_score"] = prev_scores.get(it["id"])
        if prev is None:
            it["trend"] = "new"
        elif prev - r >= 2:
            it["trend"] = "up"
        elif r - prev >= 2:
            it["trend"] = "down"
        else:
            it["trend"] = "same"  # 只挪 1 名算持平，免得 4 小时一轮的抖动全画成箭头

    def pub_item(it):
        return {"id": it["id"], "title": it["title"], "link": it["link"],
                "source": it["source"], "source_id": it["source_id"],
                "published": it["published"],
                "zh_title": it.get("zh_title", ""),
                "zh_oneliner": it.get("zh_oneliner", ""),
                "category": it["category"], "category_label": it["category_label"],
                "tier": it.get("_tier", "T2"), "tags": it.get("tags", []),
                "score": it["score"],
                "reason": it.get("reason", ""), "is_new": bool(it.get("is_new", False)),
                "trend": it.get("trend", "same"),
                "hot_score": it.get("hot_score", it["score"]),
                "prev_rank": it.get("prev_rank"),
                "prev_hot_score": it.get("prev_hot_score")}

    def pub_item_en(it):
        """pub_item 的英文版：en_* 字段替代 zh_*，理由/分类/标签用英文版。
        公开数据文件里不带任何中文翻译字段。"""
        return {"id": it["id"], "title": it["title"], "link": it["link"],
                "source": it["source"], "source_id": it["source_id"],
                "published": it["published"],
                "en_title": it.get("en_title", ""),
                "en_oneliner": it.get("en_oneliner", ""),
                "category": it["category"],
                "category_label": it.get("category_label_en", it["category"]),
                "tier": it.get("_tier", "T2"), "tags": it.get("tags_en", []),
                "score": it["score"],
                "reason": it.get("reason_en", ""), "is_new": bool(it.get("is_new", False)),
                "trend": it.get("trend", "same"),
                "hot_score": it.get("hot_score", it["score"]),
                "prev_rank": it.get("prev_rank"),
                "prev_hot_score": it.get("prev_hot_score")}

    gen_cst = now_cst.strftime("%Y年%m月%d日 %H:%M")
    gen_cst_en = fmt_gen_en(now_cst)
    # hot.json 只写最终发布的热点榜 Top 20（7 天候选只在内存里，不落盘）
    hot_data = {
        "generated_at": now.isoformat(),
        "generated_at_cst": gen_cst,
        "counts": {"total_7d": len(last_7d), "selected": len(selected),
                   "hot": len(hot), "timeline": len(timeline)},
        "hot": [pub_item(it) for it in hot],
    }
    save_json(os.path.join(data_dir, "hot.json"), hot_data, compact=True)
    # 英文版 hot.json（en/data/）：同一批榜单，英文标题/简介/理由/标签
    en_root = os.path.join(root, "en")
    en_data_dir = os.path.join(en_root, "data")
    os.makedirs(en_data_dir, exist_ok=True)
    hot_data_en = {
        "generated_at": now.isoformat(),
        "generated_at_cst": gen_cst_en,
        "counts": hot_data["counts"],
        "hot": [pub_item_en(it) for it in hot],
    }
    save_json(os.path.join(en_data_dir, "hot.json"), hot_data_en, compact=True)

    # 客户端数据按天分块（data/days/）：首页分页与搜索按需取，不再发 30 天全量文件
    def chunk_item(it):
        return {"id": it["id"], "title": it["title"],
                "zh_title": it.get("zh_title", ""),
                "zh_oneliner": it.get("zh_oneliner", ""),
                "link": it["link"], "source": it["source"],
                "source_id": it.get("source_id", ""),
                "published": it["published"],
                "score": it["score"], "tags": it.get("tags", []),
                "tier": it.get("_tier", "T2"), "category": it["category"],
                "category_label": it["category_label"]}

    def chunk_item_en(it):
        """chunk_item 的英文版：en_* 字段替代 zh_*，理由不进分块（JS 现算）。"""
        return {"id": it["id"], "title": it["title"],
                "en_title": it.get("en_title", ""),
                "en_oneliner": it.get("en_oneliner", ""),
                "link": it["link"], "source": it["source"],
                "source_id": it.get("source_id", ""),
                "published": it["published"],
                "score": it["score"], "tags": it.get("tags_en", []),
                "tier": it.get("_tier", "T2"), "category": it["category"],
                "category_label": it.get("category_label_en", it["category"])}
    days_dir = os.path.join(data_dir, "days")
    os.makedirs(days_dir, exist_ok=True)
    by_day = {}
    for it in live:
        d = it["_pub"].astimezone(CST).date().isoformat()
        by_day.setdefault(d, []).append(it)
    day_index = []
    for d in sorted(by_day, reverse=True):
        items = sorted(by_day[d], key=lambda x: x["_pub"], reverse=True)
        save_json(os.path.join(days_dir, d + ".json"),
                  {"date": d, "items": [chunk_item(it) for it in items]},
                  compact=True)
        day_index.append({"date": d, "count": len(items)})
    save_json(os.path.join(days_dir, "index.json"),
              {"updated_at": now.isoformat(), "days": day_index}, compact=True)
    # 清掉已出 30 天窗口的旧分块（index.json 不再列出它们）
    for fn in os.listdir(days_dir):
        if fn.endswith(".json") and fn != "index.json" and fn[:-5] not in by_day:
            os.remove(os.path.join(days_dir, fn))
    print(f"days: {len(day_index)} day files, "
          f"{sum(x['count'] for x in day_index)} items")
    # 英文版按天分块（en/data/days/）：与中文同一批条目，英文数据
    en_days_dir = os.path.join(en_data_dir, "days")
    os.makedirs(en_days_dir, exist_ok=True)
    en_day_index = []
    for d in sorted(by_day, reverse=True):
        items = sorted(by_day[d], key=lambda x: x["_pub"], reverse=True)
        save_json(os.path.join(en_days_dir, d + ".json"),
                  {"date": d, "items": [chunk_item_en(it) for it in items]},
                  compact=True)
        en_day_index.append({"date": d, "count": len(items)})
    save_json(os.path.join(en_days_dir, "index.json"),
              {"updated_at": now.isoformat(), "days": en_day_index}, compact=True)
    for fn in os.listdir(en_days_dir):
        if fn.endswith(".json") and fn != "index.json" and fn[:-5] not in by_day:
            os.remove(os.path.join(en_days_dir, fn))
    print(f"en days: {len(en_day_index)} day files")

    # 共享 CSS/JS 外置（assets/）：每页改引相对路径，不再内嵌整份
    assets_dir = os.path.join(root, "assets")
    os.makedirs(assets_dir, exist_ok=True)
    with open(os.path.join(assets_dir, "site.css"), "w", encoding="utf-8") as f:
        f.write(CSS)
    with open(os.path.join(assets_dir, "site.js"), "w", encoding="utf-8") as f:
        f.write(script_js(site))
    # 英文树 assets/：CSS 与中文同一份字节，JS 用英文版（同样做 slug 替换），
    # favicon 相同；赞赏二维码图片按 tips 配置原样复制（同一批图片）
    en_assets_dir = os.path.join(en_root, "assets")
    os.makedirs(en_assets_dir, exist_ok=True)
    with open(os.path.join(en_assets_dir, "site.css"), "w", encoding="utf-8") as f:
        f.write(CSS)
    with open(os.path.join(en_assets_dir, "site.js"), "w", encoding="utf-8") as f:
        f.write(script_js_en(site))
    with open(os.path.join(en_root, "favicon.svg"), "w", encoding="utf-8") as f:
        f.write(LOGO_SVG)
    for _tip in (site.get("tips") or []):
        _img = _tip.get("image", "")
        if _img.startswith("assets/"):
            _qr_src = os.path.join(root, _img)
            _qr_dst = os.path.join(en_root, _img)
            if os.path.exists(_qr_src):
                os.makedirs(os.path.dirname(_qr_dst), exist_ok=True)
                shutil.copyfile(_qr_src, _qr_dst)
    site_url = site.get("url", "")

    # 主页与热点榜
    with open(os.path.join(root, "index.html"), "w", encoding="utf-8") as f:
        f.write(render_index(site, cats, cfg, src_by_id, selected, hot, timeline,
                             gen_cst, hot_data["counts"]))
    # 全部动态页（对标 AIHOT /all）：30 天全量按时间倒序
    with open(os.path.join(root, "all.html"), "w", encoding="utf-8") as f:
        f.write(render_all(site, cats, cfg, src_by_id, selected, hot,
                           sorted(live, key=lambda x: x["_pub"], reverse=True),
                           gen_cst))
    with open(os.path.join(root, "hot.html"), "w", encoding="utf-8") as f:
        f.write(render_hot(site, hot, gen_cst, hot_data["counts"], cfg))
    # 英文版主页 / 全部动态 / 热点榜
    with open(os.path.join(en_root, "index.html"), "w", encoding="utf-8") as f:
        f.write(render_index(site, cats, cfg, src_by_id, selected, hot, timeline,
                             gen_cst_en, hot_data["counts"], lang="en"))
    with open(os.path.join(en_root, "all.html"), "w", encoding="utf-8") as f:
        f.write(render_all(site, cats, cfg, src_by_id, selected, hot,
                           sorted(live, key=lambda x: x["_pub"], reverse=True),
                           gen_cst_en, lang="en"))
    with open(os.path.join(en_root, "hot.html"), "w", encoding="utf-8") as f:
        f.write(render_hot(site, hot, gen_cst_en, hot_data["counts"], cfg, lang="en"))

    # 静态页：收藏 / 我的 / 更新日志 / 关于 / 条款 / 隐私（每轮都重写，内容不依赖抓取）
    changelog = []
    changelog_path = os.path.join(data_dir, "changelog.json")
    if os.path.exists(changelog_path):
        try:
            changelog = load_json(changelog_path).get("entries", [])
        except (json.JSONDecodeError, AttributeError):
            changelog = []
    changelog_version = changelog[0]["version"] if changelog else ""
    with open(os.path.join(root, "starred.html"), "w", encoding="utf-8") as f:
        f.write(render_starred(site))
    with open(os.path.join(root, "more.html"), "w", encoding="utf-8") as f:
        f.write(render_more(site, changelog_version))
    with open(os.path.join(root, "changelog.html"), "w", encoding="utf-8") as f:
        f.write(render_changelog(site, changelog))
    with open(os.path.join(root, "about.html"), "w", encoding="utf-8") as f:
        f.write(render_about(site))
    with open(os.path.join(root, "terms.html"), "w", encoding="utf-8") as f:
        f.write(render_terms(site))
    with open(os.path.join(root, "privacy.html"), "w", encoding="utf-8") as f:
        f.write(render_privacy(site))
    with open(os.path.join(root, "404.html"), "w", encoding="utf-8") as f:
        f.write(render_404(site))
    # 英文版静态页（404 只有站根一份双语版，不进 en/ 树）
    with open(os.path.join(en_root, "starred.html"), "w", encoding="utf-8") as f:
        f.write(render_starred(site, lang="en"))
    with open(os.path.join(en_root, "more.html"), "w", encoding="utf-8") as f:
        f.write(render_more(site, changelog_version, lang="en"))
    with open(os.path.join(en_root, "changelog.html"), "w", encoding="utf-8") as f:
        f.write(render_changelog(site, changelog, lang="en"))
    with open(os.path.join(en_root, "about.html"), "w", encoding="utf-8") as f:
        f.write(render_about(site, lang="en"))
    with open(os.path.join(en_root, "terms.html"), "w", encoding="utf-8") as f:
        f.write(render_terms(site, lang="en"))
    with open(os.path.join(en_root, "privacy.html"), "w", encoding="utf-8") as f:
        f.write(render_privacy(site, lang="en"))

    # 主题页（B11）：按标签从 30 天全量里取条目，每标签一页 + 索引页
    tag_items = {}
    for it in live:
        for t in it.get("tags", []):
            tag_items.setdefault(t, []).append(it)
    tag_counts = []
    topics_dir = os.path.join(root, "topics")
    os.makedirs(topics_dir, exist_ok=True)
    _topic_entries = []
    for label in sorted(tag_items, key=lambda l: -len(tag_items[l])):
        items = sorted(tag_items[label], key=lambda x: x["_pub"], reverse=True)[:50]
        slug = TAG_SLUGS.get(label, label)
        tag_counts.append((label, slug, len(tag_items[label])))
        _topic_entries.append((label, slug, items))
    for label, slug, items in _topic_entries:
        with open(os.path.join(topics_dir, slug + ".html"), "w", encoding="utf-8") as f:
            f.write(render_topic(site, label, slug, [pub_item(it) for it in items],
                                 all_topics=[(lb, sl) for lb, sl, _ in tag_counts]))
    # 清理过期主题页：标签集合随映射变化，旧 slug 文件不删会残留，
    # sitemap 只列当前页，geo-audit 会把残留文件判为漏页
    _keep = {s + ".html" for _, s, _ in tag_counts}
    for _fn in os.listdir(topics_dir):
        if _fn.endswith(".html") and _fn not in _keep:
            os.remove(os.path.join(topics_dir, _fn))
    with open(os.path.join(root, "topics.html"), "w", encoding="utf-8") as f:
        f.write(render_topics_index(site, tag_counts))
    # 英文版主题页：同一批 slug，英文标签
    tag_items_en = {}
    for it in live:
        for t in it.get("tags_en", []):
            tag_items_en.setdefault(t, []).append(it)
    tag_counts_en = []
    en_topics_dir = os.path.join(en_root, "topics")
    os.makedirs(en_topics_dir, exist_ok=True)
    _topic_entries_en = []
    for label in sorted(tag_items_en, key=lambda l: -len(tag_items_en[l])):
        items = sorted(tag_items_en[label], key=lambda x: x["_pub"], reverse=True)[:50]
        slug = TAG_SLUGS_EN.get(label, label)
        tag_counts_en.append((label, slug, len(tag_items_en[label])))
        _topic_entries_en.append((label, slug, items))
    for label, slug, items in _topic_entries_en:
        with open(os.path.join(en_topics_dir, slug + ".html"), "w", encoding="utf-8") as f:
            f.write(render_topic(site, label, slug, [pub_item_en(it) for it in items], lang="en",
                                 all_topics=[(lb, sl) for lb, sl, _ in tag_counts_en]))
    _keep_en = {s + ".html" for _, s, _ in tag_counts_en}
    for _fn in os.listdir(en_topics_dir):
        if _fn.endswith(".html") and _fn not in _keep_en:
            os.remove(os.path.join(en_topics_dir, _fn))
    with open(os.path.join(en_root, "topics.html"), "w", encoding="utf-8") as f:
        f.write(render_topics_index(site, tag_counts_en, lang="en"))

    # RSS / robots / sitemap / favicon（C5；每轮都写）
    feed_items = sorted(recent_48h, key=lambda x: x["score"], reverse=True)[:20]
    with open(os.path.join(root, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(build_feed_xml(site, [pub_item(it) for it in feed_items]))
    with open(os.path.join(en_root, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(build_feed_xml(site, [pub_item_en(it) for it in feed_items], lang="en"))
    # robots.txt（SEO/GEO：明确放行 AI 爬虫，禁高频低价值抓取；llms.txt 见下方）
    with open(os.path.join(root, "robots.txt"), "w", encoding="utf-8") as f:
        f.write(build_robots_txt(site))
    with open(os.path.join(root, "favicon.svg"), "w", encoding="utf-8") as f:
        f.write(LOGO_SVG)
    # sitemap.xml：真实 lastmod + 全量页面（历史 + 本轮 live + 磁盘已有详情页/存档页）
    today_iso = now_cst.strftime("%Y-%m-%d")
    sitemap_entries = {}

    def _add_sitemap(path, lastmod):
        # 空字符串是首页（规范根路径 /），必须入 sitemap，不能被真值判断丢掉
        if path != "404.html" and path not in sitemap_entries:
            sitemap_entries[path] = lastmod or today_iso

    for _p in ["", "all.html", "hot.html", "daily.html", "weekly.html", "monthly.html",
               "starred.html", "more.html", "changelog.html", "about.html",
               "terms.html", "privacy.html", "topics.html",
               "daily/archive.html", "feed.xml", "geo-audit.html"]:
        _add_sitemap(_p, today_iso)
    for _l, slug, _n in tag_counts:
        _add_sitemap("topics/" + slug + ".html", today_iso)
    # 英文枢纽页紧跟中文枢纽页（2026-12-19 每日流量改进）：此前英文枢纽页排在
    # 全部中文详情页之后（sitemap 第 ~3900 行），Bing 只收英文详情页、枢纽页
    # 至今未收录；不删任何 URL，只把双语枢纽页都提到详情页之前。
    for _p in ["en/", "en/all.html", "en/hot.html", "en/daily.html", "en/weekly.html",
               "en/monthly.html", "en/starred.html", "en/more.html",
               "en/changelog.html", "en/about.html", "en/terms.html",
               "en/privacy.html", "en/topics.html", "en/daily/archive.html",
               "en/feed.xml"]:
        _add_sitemap(_p, today_iso)
    for _l, slug, _n in tag_counts_en:
        _add_sitemap("en/topics/" + slug + ".html", today_iso)
    _pub_dates = {}
    for _it in live:
        _pub_dates[_it["id"]] = _it["_pub"].astimezone(CST).date().isoformat()
    for _it_id, _it in history.items():
        _pub_dates.setdefault(_it_id, (_it.get("published") or "")[:10] or today_iso)
    for _it_id in [_it["id"] for _it in live]:
        _add_sitemap("items/" + _it_id + ".html", _pub_dates.get(_it_id, today_iso))
    for _sub in ("daily", "weekly", "monthly"):
        _sub_dir = os.path.join(root, _sub)
        if os.path.isdir(_sub_dir):
            for _fn in sorted(os.listdir(_sub_dir)):
                if _fn.endswith(".html"):
                    _add_sitemap(f"{_sub}/{_fn}",
                                 _sitemap_lastmod(_sub, _fn, today_iso))
    _items_dir = os.path.join(root, "items")
    if os.path.isdir(_items_dir):
        for _fn in sorted(os.listdir(_items_dir)):
            if _fn.endswith(".html"):
                _add_sitemap("items/" + _fn, _pub_dates.get(_fn[:-5], today_iso))
    # 英文树 sitemap：枢纽页已在中文枢纽页后提前入站（见上），这里只追加
    # 英文详情页与存档页。
    for _it_id in [_it["id"] for _it in live]:
        _add_sitemap("en/items/" + _it_id + ".html", _pub_dates.get(_it_id, today_iso))
    for _sub in ("daily", "weekly", "monthly"):
        _sub_dir = os.path.join(en_root, _sub)
        if os.path.isdir(_sub_dir):
            for _fn in sorted(os.listdir(_sub_dir)):
                if _fn.endswith(".html"):
                    _add_sitemap(f"en/{_sub}/{_fn}",
                                 _sitemap_lastmod(_sub, _fn, today_iso))
    _en_items_dir = os.path.join(en_root, "items")
    if os.path.isdir(_en_items_dir):
        for _fn in sorted(os.listdir(_en_items_dir)):
            if _fn.endswith(".html"):
                _add_sitemap("en/items/" + _fn, _pub_dates.get(_fn[:-5], today_iso))
    sm = ["<?xml version=\"1.0\" encoding=\"UTF-8\"?>",
          "<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">"]
    for _p, _lm in sitemap_entries.items():
        sm.append(f"<url><loc>{site_url}/{_p}</loc><lastmod>{_lm}</lastmod></url>")
    sm.append("</urlset>")
    with open(os.path.join(root, "sitemap.xml"), "w", encoding="utf-8") as f:
        f.write("\n".join(sm) + "\n")
    # llms.txt：每轮重写，给 AI 客户端的站点说明 + 机器可读入口
    with open(os.path.join(root, "llms.txt"), "w", encoding="utf-8") as f:
        f.write(build_llms_txt(site, cats, today_iso))
    with open(os.path.join(en_root, "llms.txt"), "w", encoding="utf-8") as f:
        f.write(build_llms_txt(site, cats, today_iso, lang="en"))
    print(f"fetch: {fetched} items parsed from {len(sources) - len(failed)}/{len(sources)} sources"
          + (f"; failed: {failed}" if failed else ""))
    print(f"history: {len(history)} items; 7d: {len(last_7d)}; "
          f"selected: {len(selected)}; hot: {len(hot)}; timeline: {len(timeline)}; "
          f"topics: {len(tag_counts)}")

    if args.daily:
        def build_period(kind, pool, window_label):
            pool_sorted = sorted(pool, key=lambda x: x["score"], reverse=True)
            items = dedup_topics(pool_sorted)[:sc["daily_top"]]
            per_cat = {}
            for it in items:
                per_cat[it["category_label"]] = per_cat.get(it["category_label"], 0) + 1
            cat_part = "、".join(f"{k} {v} 条" for k, v in per_cat.items()) or "无"
            head = (f"头条：{items[0].get('zh_title') or items[0]['title']}"
                    if items else "暂无精选")
            date_str = now_cst.strftime("%Y年%m月%d日")
            date_iso = now_cst.strftime("%Y-%m-%d")
            if kind == "daily":
                key = date_iso
                label = date_str
            elif kind == "weekly":
                iso_y, iso_w, _ = now_cst.isocalendar()
                key = f"{iso_y}-W{iso_w:02d}"
                label = f"{iso_y}年第{iso_w}周"
            else:
                key = now_cst.strftime("%Y-%m")
                label = now_cst.strftime("%Y年%m月")
            return {
                "kind": kind, "key": key, "label": label,
                "date": date_str, "date_iso": date_iso,
                "issue": issue_no(kind, date_iso),
                "generated_at": now.isoformat(),
                "summary": (f"{window_label}共收录 {len(pool)} 条动态，精选 "
                            f"{len(items)} 条（{cat_part}）。{head}。"),
                "items": [pub_item(it) for it in items],
            }

        def build_period_en(kind, pool, window_label_en):
            """build_period 的英文版：同一批条目，英文日期/导读/条目数据。
            导读含本轮池子规模（仅新报告有该数据）。"""
            pool_sorted = sorted(pool, key=lambda x: x["score"], reverse=True)
            items = dedup_topics(pool_sorted)[:sc["daily_top"]]
            per_cat = {}
            for it in items:
                lab = it.get("category_label_en") or it["category"]
                per_cat[lab] = per_cat.get(lab, 0) + 1
            cat_part = ", ".join(f"{k} {v}" for k, v in per_cat.items()) or "none"
            head = (f"Headline: {items[0].get('en_title') or items[0]['title']}"
                    if items else "No picks yet")
            date_iso = now_cst.strftime("%Y-%m-%d")
            date_str = en_date_str(date_iso)
            if kind == "daily":
                key = date_iso
                label = en_short(date_iso)
            elif kind == "weekly":
                iso_y, iso_w, _ = now_cst.isocalendar()
                key = f"{iso_y}-W{iso_w:02d}"
                label = f"Week {iso_w}, {iso_y}"
            else:
                key = now_cst.strftime("%Y-%m")
                label = f"{MONTHS_EN[now_cst.month - 1]} {now_cst.year}"
            return {
                "kind": kind, "key": key, "label": label,
                "date": date_str, "date_iso": date_iso,
                "issue": issue_no(kind, date_iso),
                "generated_at": now.isoformat(),
                "summary": (f"{len(pool)} items collected in the {window_label_en}, "
                            f"{len(items)} picks ({cat_part}). {head}."),
                "items": [pub_item_en(it) for it in items],
            }

        def en_report(rep):
            """把一份中文存档报告转成英文版：条目按链接从 zh_draft 取 en_*，
            日期/标签/导读现场拼英文；不写 en/data/* 存档 JSON，存档只读中文版。
            导读为短式（池子规模未存档）。"""
            items = []
            for pit in rep["items"]:
                tr = zh_map.get(norm_link(pit.get("link", ""))) or {}
                it = dict(pit)
                it.pop("zh_title", None)
                it.pop("zh_oneliner", None)
                it["source"] = SOURCE_NAMES_EN.get(pit.get("source"), pit.get("source"))
                it["en_title"] = tr.get("en_title", "")
                it["en_oneliner"] = tr.get("en_oneliner", "")
                it["category_label"] = cat_label_en.get(
                    pit.get("category"), pit.get("category_label", ""))
                it["tags"] = [TAG_LABELS_EN.get(t, t) for t in pit.get("tags", [])][:3]
                try:
                    _pub = datetime.fromisoformat(pit["published"])
                    if _pub.tzinfo is None:
                        _pub = _pub.replace(tzinfo=timezone.utc)
                except (ValueError, KeyError):
                    _pub = now
                shim = {"title": pit["title"], "summary": "",
                        "_tier": pit.get("tier", "T2"), "_pub": _pub}
                it["reason"] = reason_for_en(shim, cfg, now)
                items.append(it)
            per_cat = {}
            for it in items:
                per_cat[it["category_label"]] = per_cat.get(it["category_label"], 0) + 1
            cat_part = ", ".join(f"{k} {v}" for k, v in per_cat.items()) or "none"
            head = (f"Headline: {items[0].get('en_title') or items[0]['title']}"
                    if items else "No picks")
            kind = rep["kind"]
            date_iso = rep["date_iso"]
            if kind == "daily":
                label = en_short(date_iso)
            elif kind == "weekly":
                _y, _w = rep["key"].split("-W")
                label = f"Week {int(_w)}, {_y}"
            else:
                _y, _m = rep["key"].split("-")
                label = f"{MONTHS_EN[int(_m) - 1]} {_y}"
            return {"kind": kind, "key": rep["key"], "label": label,
                    "date": en_date_str(date_iso), "date_iso": date_iso,
                    "issue": rep["issue"],
                    "generated_at": rep.get("generated_at", ""),
                    "summary": f"{len(items)} picks ({cat_part}). {head}.",
                    "items": items}

        def render_archived(kind, reports, out_dir):
            """渲染某类全部存档页（带上一期/下一期）；out_dir 为 daily/weekly/monthly。"""
            os.makedirs(os.path.join(root, out_dir), exist_ok=True)
            for i, rep in enumerate(reports):
                prev = None
                nxt = None
                if i + 1 < len(reports):
                    prev = (reports[i + 1]["label"], reports[i + 1]["key"] + ".html")
                if i > 0:
                    nxt = (reports[i - 1]["label"], reports[i - 1]["key"] + ".html")
                with open(os.path.join(root, out_dir, rep["key"] + ".html"),
                          "w", encoding="utf-8") as f:
                    f.write(render_period(site, kind, rep, base="../", prev=prev,
                                          next_=nxt,
                                          canonical=f"{site_url}/{out_dir}/{rep['key']}.html",
                                          rel_path=f"{out_dir}/{rep['key']}.html"))

        def current_page(kind, cur, reports, out_dir):
            """当前页（daily.html/weekly.html/monthly.html，站根）：上一期指向上一个存档。"""
            prev = None
            older = [r for r in reports if r["key"] != cur["key"]]
            if older:
                prev = (older[0]["label"], f"{out_dir}/{older[0]['key']}.html")
            with open(os.path.join(root, kind + ".html"), "w", encoding="utf-8") as f:
                f.write(render_period(site, kind, cur, base="", prev=prev, next_=None,
                                      canonical=f"{site_url}/{kind}.html",
                                      rel_path=kind + ".html"))

        def render_archived_en(kind, reports, out_dir, fresh_en, use_fresh):
            """英文版存档页：与中文同一批报告；新报告用带池子规模的英文版，
            旧报告现场转英文（use_fresh 只在快照本轮新写时为真，与中文一致）。"""
            en_reports = [
                (fresh_en if (use_fresh and r["key"] == fresh_en["key"]) else en_report(r))
                for r in reports]
            os.makedirs(os.path.join(en_root, out_dir), exist_ok=True)
            for i, en_rep in enumerate(en_reports):
                prev = None
                nxt = None
                if i + 1 < len(en_reports):
                    prev = (en_reports[i + 1]["label"], en_reports[i + 1]["key"] + ".html")
                if i > 0:
                    nxt = (en_reports[i - 1]["label"], en_reports[i - 1]["key"] + ".html")
                with open(os.path.join(en_root, out_dir, en_rep["key"] + ".html"),
                          "w", encoding="utf-8") as f:
                    f.write(render_period(site, kind, en_rep, base="../", prev=prev,
                                          next_=nxt,
                                          canonical=f"{site_url}/en/{out_dir}/{en_rep['key']}.html",
                                          lang="en",
                                          rel_path=f"{out_dir}/{en_rep['key']}.html"))

        def current_page_en(kind, cur_en, reports, out_dir):
            """英文版当前页（en/daily.html 等）：上一期指向上一个存档。"""
            prev = None
            older = [r for r in reports if r["key"] != cur_en["key"]]
            if older:
                prev_en = en_report(older[0])
                prev = (prev_en["label"], f"{out_dir}/{older[0]['key']}.html")
            with open(os.path.join(en_root, kind + ".html"), "w", encoding="utf-8") as f:
                f.write(render_period(site, kind, cur_en, base="", prev=prev, next_=None,
                                      canonical=f"{site_url}/en/{kind}.html",
                                      lang="en", rel_path=kind + ".html"))

        # --- 日报（每天一份存档）
        last_24h = [it for it in live if (now - it["_pub"]) <= timedelta(hours=sc["daily_hours"])]
        daily = build_period("daily", last_24h, "过去 24 小时")
        save_json(os.path.join(data_dir, "daily.json"), daily)
        daily_data_dir = os.path.join(data_dir, "daily")
        os.makedirs(daily_data_dir, exist_ok=True)
        save_json(os.path.join(daily_data_dir, daily["key"] + ".json"), daily)
        daily_reports = load_period_archive(daily_data_dir)
        render_archived("daily", daily_reports, "daily")
        current_page("daily", daily, daily_reports, "daily")
        print(f"daily: {daily['date']}, {len(daily['items'])} items, 第 {daily['issue']} 期")
        daily_en = build_period_en("daily", last_24h, "past 24 hours")
        save_json(os.path.join(en_data_dir, "daily.json"), daily_en)
        render_archived_en("daily", daily_reports, "daily", daily_en, True)
        current_page_en("daily", daily_en, daily_reports, "daily")
        print(f"en daily: {daily_en['date']}, {len(daily_en['items'])} items")

        # --- 周报（滚动 7 天精选；每周只存一份快照）
        last_7d_sorted = sorted(last_7d, key=lambda x: x["score"], reverse=True)
        weekly = build_period("weekly", last_7d_sorted, "过去 7 天")
        save_json(os.path.join(data_dir, "weekly.json"), weekly)
        weekly_data_dir = os.path.join(data_dir, "weekly")
        os.makedirs(weekly_data_dir, exist_ok=True)
        weekly_new = not os.path.exists(os.path.join(weekly_data_dir, weekly["key"] + ".json"))
        if weekly_new:
            save_json(os.path.join(weekly_data_dir, weekly["key"] + ".json"), weekly)
        weekly_reports = load_period_archive(weekly_data_dir)
        render_archived("weekly", weekly_reports, "weekly")
        current_page("weekly", weekly, weekly_reports, "weekly")
        print(f"weekly: {weekly['label']}, {len(weekly['items'])} items, 第 {weekly['issue']} 期")
        weekly_en = build_period_en("weekly", last_7d_sorted, "past 7 days")
        save_json(os.path.join(en_data_dir, "weekly.json"), weekly_en)
        render_archived_en("weekly", weekly_reports, "weekly", weekly_en, weekly_new)
        current_page_en("weekly", weekly_en, weekly_reports, "weekly")
        print(f"en weekly: {weekly_en['label']}, {len(weekly_en['items'])} items")

        # --- 月报（滚动 30 天精选；每月只存一份快照）
        last_30d = [it for it in live if (now - it["_pub"]) <= timedelta(days=30)]
        monthly = build_period("monthly", last_30d, "过去 30 天")
        save_json(os.path.join(data_dir, "monthly.json"), monthly)
        monthly_data_dir = os.path.join(data_dir, "monthly")
        os.makedirs(monthly_data_dir, exist_ok=True)
        monthly_new = not os.path.exists(os.path.join(monthly_data_dir, monthly["key"] + ".json"))
        if monthly_new:
            save_json(os.path.join(monthly_data_dir, monthly["key"] + ".json"), monthly)
        monthly_reports = load_period_archive(monthly_data_dir)
        render_archived("monthly", monthly_reports, "monthly")
        current_page("monthly", monthly, monthly_reports, "monthly")
        print(f"monthly: {monthly['label']}, {len(monthly['items'])} items, 第 {monthly['issue']} 期")
        monthly_en = build_period_en("monthly", last_30d, "past 30 days")
        save_json(os.path.join(en_data_dir, "monthly.json"), monthly_en)
        render_archived_en("monthly", monthly_reports, "monthly", monthly_en, monthly_new)
        current_page_en("monthly", monthly_en, monthly_reports, "monthly")
        print(f"en monthly: {monthly_en['label']}, {len(monthly_en['items'])} items")

        # --- 往期存档页（B8/B9）：日报按月分组；周报、月报各列一组
        def arch_entry(rep, file_href, date_short):
            return {"date_iso": rep["date_iso"], "date_short": date_short,
                    "file": file_href, "issue": rep["issue"],
                    "count": len(rep["items"])}
        d_entries = [arch_entry(r, r["key"] + ".html",
                                datetime.strptime(r["date_iso"], "%Y-%m-%d").strftime("%m月%d日"))
                     for r in daily_reports]
        w_entries = [arch_entry(r, "../weekly/" + r["key"] + ".html", r["label"])
                     for r in weekly_reports]
        m_entries = [arch_entry(r, "../monthly/" + r["key"] + ".html", r["label"])
                     for r in monthly_reports]
        os.makedirs(os.path.join(root, "daily"), exist_ok=True)
        with open(os.path.join(root, "daily", "archive.html"), "w", encoding="utf-8") as f:
            f.write(render_archive(site, d_entries, w_entries, m_entries))
        d_entries_en = [arch_entry(r, r["key"] + ".html", en_short(r["date_iso"]))
                        for r in daily_reports]
        w_entries_en = [arch_entry(r, "../weekly/" + r["key"] + ".html",
                                   en_report(r)["label"]) for r in weekly_reports]
        m_entries_en = [arch_entry(r, "../monthly/" + r["key"] + ".html",
                                   en_report(r)["label"]) for r in monthly_reports]
        os.makedirs(os.path.join(en_root, "daily"), exist_ok=True)
        with open(os.path.join(en_root, "daily", "archive.html"), "w", encoding="utf-8") as f:
            f.write(render_archive(site, d_entries_en, w_entries_en, m_entries_en, lang="en"))
        # sitemap 补上本轮新出的存档页（主 sitemap 已扫描磁盘，只补还没有的；
        # lastmod 用报告真实日期，不再全写当天）
        try:
            with open(os.path.join(root, "sitemap.xml"), encoding="utf-8") as _sf:
                _existing_locs = set(re.findall(r"<loc>([^<]+)</loc>", _sf.read()))
        except OSError:
            _existing_locs = set()
        _sm_extra = []
        for _out, _reps in (("daily", daily_reports), ("weekly", weekly_reports),
                            ("monthly", monthly_reports)):
            for _r in _reps:
                for _prefix in ("", "en/"):
                    _loc = f"{site_url}/{_prefix}{_out}/{_r['key']}.html"
                    if _loc not in _existing_locs:
                        _sm_extra.append(f"<url><loc>{_loc}</loc>"
                                         f"<lastmod>{_r['date_iso']}</lastmod></url>")
        if _sm_extra:
            with open(os.path.join(root, "sitemap.xml"), encoding="utf-8") as _sf:
                _sm_text = _sf.read()
            _sm_text = _sm_text.replace("</urlset>",
                                        "\n".join(_sm_extra) + "\n</urlset>")
            with open(os.path.join(root, "sitemap.xml"), "w", encoding="utf-8") as f:
                f.write(_sm_text)
        print(f"archive: daily {len(d_entries)}, weekly {len(w_entries)}, monthly {len(m_entries)}")

    # --- 文章详情页（items/<id>.html）：30 天库里的每条内容各一页；
    # 旧条目过期后页面留着当永久链接，不删除。
    daily_issue = {}
    daily_issue_en = {}
    for rep in load_period_archive(os.path.join(data_dir, "daily")):
        for it in rep.get("items", []):
            if it["id"] not in daily_issue:
                daily_issue[it["id"]] = {"issue": rep["issue"],
                                         "date": rep["date"],
                                         "key": rep["key"]}
                daily_issue_en[it["id"]] = {"issue": rep["issue"],
                                            "date": en_date_str(rep["date_iso"]),
                                            "key": rep["key"]}
    sel_ids = {it["id"] for it in selected}
    items_dir = os.path.join(root, "items")
    os.makedirs(items_dir, exist_ok=True)
    en_items_dir = os.path.join(en_root, "items")
    os.makedirs(en_items_dir, exist_ok=True)
    by_cat = {}
    by_src = {}
    for it in live:
        by_cat.setdefault(it["category"], []).append(it)
        by_src.setdefault(it["source_id"], []).append(it)
    for lst in list(by_cat.values()) + list(by_src.values()):
        lst.sort(key=lambda x: x["score"], reverse=True)
    n_items = 0
    for it in live:
        picked = []
        for cand in by_cat.get(it["category"], []):
            if cand["id"] != it["id"] and cand not in picked:
                picked.append(cand)
            if len(picked) >= 5:
                break
        if len(picked) < 5:
            for cand in by_src.get(it["source_id"], []):
                if cand["id"] != it["id"] and cand not in picked:
                    picked.append(cand)
                if len(picked) >= 5:
                    break
        # 详情页只用 pub_item 的发布字段（标题 + 一句话简介），不并完整摘要。
        detail = dict(pub_item(it))
        with open(os.path.join(items_dir, it["id"] + ".html"), "w", encoding="utf-8") as f:
            f.write(render_item(site, detail, [pub_item(r) for r in picked],
                                it["id"] in sel_ids,
                                daily_issue.get(it["id"])))
        detail_en = pub_item_en(it)
        with open(os.path.join(en_items_dir, it["id"] + ".html"), "w", encoding="utf-8") as f:
            f.write(render_item(site, detail_en, [pub_item_en(r) for r in picked],
                                it["id"] in sel_ids,
                                daily_issue_en.get(it["id"]), lang="en"))
        n_items += 1
    # 工具站收录门：删掉被拦下的条目残留的详情页（中英两棵树），否则旧
    # 文章页仍可通过直接链接访问；30 天窗口外已过期的工具页按原规则保留。
    _live_ids = {it["id"] for it in live}
    _removed = 0
    for _d in (items_dir, en_items_dir):
        for _fn in os.listdir(_d):
            if _fn.endswith(".html") and _fn[:-5] in history and _fn[:-5] not in _live_ids:
                os.remove(os.path.join(_d, _fn))
                _removed += 1
    if _removed:
        print(f"gate: removed {_removed} stale detail pages")
    print(f"items: {n_items} detail pages (x2 trees)")
    print(f"en: {len(tag_counts_en)} topics, {len(en_day_index)} day files")
    # --- /geo-audit 自检页 + 数据（SEO/GEO：每轮生成后自检，日报复用同一份数据）---
    geo_html, geo_data = build_geo_audit(site, root, site_url, today_iso)
    with open(os.path.join(root, "geo-audit.html"), "w", encoding="utf-8") as f:
        f.write(geo_html)
    save_json(os.path.join(data_dir, "geo-audit.json"), geo_data)
    print(f"geo-audit: {geo_data['summary']['passed']} passed, "
          f"{geo_data['summary']['warn']} warn, {geo_data['summary']['failed']} failed")


if __name__ == "__main__":
    main()
