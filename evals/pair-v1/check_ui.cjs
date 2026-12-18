// 仅供 check_ui.py 在隔离目录内启动。使用本机已安装的 Playwright 或其 CLI 自带的核心库，不下载浏览器。
const fs = require("node:fs");
const path = require("node:path");
const { isDeepStrictEqual } = require("node:util");

const states = { passed: "通过", failed: "未通过", missing: "未覆盖", stale: "已失效", error: "执行异常", pending: "待验证" };
const kinds = { preserve: "保持原有行为", repair: "一并修复", none: "" }; // 无相邻证据时不虚构行为类型。
const timings = { before: "首次源码修改前登记", after: "首次源码修改后登记", unknown: "登记时序未知" };
const reasons = { absent: "未提供相邻证据", duplicate: "观察项重复", unlocated: "公开依据无法定位", invalid: "证据无效",
  removed: "重登后移除观察项", changed: "重登后条件变化" }; // 失效与异常可直接由状态表述，避免重复展示。
const pairSelector = 'section[aria-label="主例与相邻行为"]'; // 与真实详情页的无障碍分区一致。
const root = path.resolve(__dirname, "../../output/pair-v1/ui"); // 只在临时目录进行模拟切换和下载。

/** 检查布尔条件 ok。失败只抛校验名称 label，不把原始载荷或页面正文写到标准输出。 */
function ensure(ok, label) {
  if (!ok) throw new Error(label);
}

/** 返回已安装的本地 Playwright 核心库。依次查找项目、前端、桌面和本地 CLI 缓存，不运行 npm。 */
function playwright() {
  const cache = path.join(process.env.LOCALAPPDATA, "npm-cache", "_npx");
  const dirs = [__dirname, path.resolve(__dirname, "../../frontend"), path.resolve(__dirname, "../../desktop")];
  if (fs.existsSync(cache)) {
    for (const name of fs.readdirSync(cache).sort()) {
      if (!/^[a-f0-9]{16}$/.test(name)) continue;
      const dir = path.join(cache, name);
      if (fs.existsSync(path.join(dir, "node_modules/@playwright/cli/package.json"))) dirs.push(dir);
    }
  }
  return require(require.resolve("playwright-core", { paths: dirs }));
}

/** 从指定页面响应 response 提取 JSON。检查 HTTP 状态和隐私标记 marker，返回解析结果。 */
async function responseJson(response, marker) {
  ensure(response.ok(), "只读接口状态异常");
  ensure(response.headers()["cache-control"]?.includes("no-store"), "只读报告缺少禁止缓存响应头");
  const body = await response.text();
  ensure(!body.includes(marker), "响应中出现私有字段");
  return JSON.parse(body);
}

/** 对照详情响应 actual 与预先登记的安全投影 expected，无返回值，逐行核对官方状态及行为证据。 */
function verifyData(actual, expected) {
  ensure(actual.id === expected.id && actual.trials.length === expected.trials.length, "报告身份或试次数异常");
  for (const [i, row] of expected.trials.entries()) {
    const trial = actual.trials[i];
    ensure(trial.run_id === row.run_id && trial.grade.status === "failed" &&
      isDeepStrictEqual(trial.entry?.behavior_pair, row.entry.behavior_pair), "详情证据与离线样例不符");
    const pair = row.entry.behavior_pair;
    const unavailable = [pair.primary, pair.neighbor].some(/* 只保留当前版本的候选观察。 */ state =>
      ["pending", "stale"].includes(state));
    ensure(isDeepStrictEqual(Object.keys(trial.grade), ["status"]) &&
      isDeepStrictEqual(Object.keys(trial.entry.baseline), ["status"]) &&
      (unavailable ? !trial.entry.candidate : isDeepStrictEqual(Object.keys(trial.entry.candidate), ["status"])),
      "评分或验证含多余原文");
  }
}

/** 逐行操作 page 中的摘要按钮，核对 expected 的主例、相邻行为、版本和反馈。marker 绝不能出现在页面。 */
async function verifyRows(page, expected, marker) {
  await page.locator("details.evaluation-trial").first().waitFor();
  ensure(await page.locator("details.evaluation-trial").count() === expected.trials.length, "页面试次数不符");
  for (const row of expected.trials) {
    const trial = page.locator("#trial-" + row.run_id);
    if (await trial.getAttribute("open") === null) await trial.locator(":scope > summary").click();
    const panel = trial.locator(pairSelector);
    await panel.waitFor();
    const pair = row.entry.behavior_pair;
    const text = (await panel.innerText()).replace(/\s/g, "");
    const primary = text.indexOf("主例");
    const neighbor = text.indexOf("相邻行为", primary + 2);
    ensure(primary >= 0 && neighbor >= 0, "主例或相邻行为标签缺失");
    // 优先识别“未通过”，防止“通过”被子串命中。
    const pattern = /未通过|通过|未覆盖|已失效|执行异常|待验证/;
    ensure(text.slice(primary, neighbor).match(pattern)?.[0] === states[pair.primary] &&
      text.slice(neighbor).match(pattern)?.[0] === states[pair.neighbor], "页面行为状态不符");
    ensure(text.includes("证据版本" + pair.version) && text.includes(timings[pair.timing]) &&
      text.includes(pair.feedback ? "已发出差异提示" : "未发出差异提示"), "时机、版本或差异提示不符");
    if (kinds[pair.kind]) ensure(text.includes(kinds[pair.kind]), "相邻行为类别不符");
    if (reasons[pair.reason]) ensure(text.includes(reasons[pair.reason]), "证据原因不符");
    ensure(await trial.getAttribute("data-grade") === "failed" && (await trial.innerText()).includes("独立评分"),
      "行为结果替代了独立评分");
    ensure(!await trial.locator("pre").count(), "试次包含未脱敏的命令或输出");
    await trial.locator(":scope > summary").click();
  }
  ensure(!(await page.content()).includes(marker), "页面出现私有字段");
}

/** 在 page 上点击导出并等待真实下载到 file，校验 expected 的完整白名单和文件内容，无返回值。 */
async function download(page, expected, file) {
  const link = page.getByRole("link", { name: "导出行为对照 JSON" });
  const url = "/api/evaluations/" + expected.id + "/behavior-pairs.json";
  ensure(await link.getAttribute("href") === url, "导出路径不符");
  const waiting = page.waitForEvent("download");
  await link.click();
  const item = await waiting;
  ensure(new URL(item.url()).pathname === url && item.suggestedFilename().endsWith(".json"), "下载来源不符");
  await item.saveAs(file);
  ensure(isDeepStrictEqual(JSON.parse(fs.readFileSync(file, "utf8")), expected), "导出存在额外字段或内容异常");
}

/** 在浏览器 page 上操作 origin 的真实报告界面。fixture 含刷新前后对照和普通报告编号，返回首屏文档。 */
async function verify(page, origin, fixture) {
  const { current, revised, ordinary, private: marker } = fixture;
  const listing = origin + "/api/evaluations";
  const detail = listing + "/" + current.id;
  const listResponse = page.waitForResponse(listing);
  const html = await page.goto(origin + "/evaluations", { waitUntil: "domcontentloaded" });
  const received = await html.text();
  const list = await responseJson(await listResponse, marker);
  ensure(list.unreadable === 0 && list.items.length === 2 && list.items.every(
    /* 内部报告及原始试次均不出现在列表中。 */ row => [current.id, ordinary].includes(row.id) && !row.trials),
    "列表未隔离内部数据");
  const selected = page.locator('a.evaluation-row[href="/evaluations/' + current.id + '"]');
  await selected.waitFor();
  ensure((await selected.innerText()).includes("行为对照") && !(await page.content()).includes(marker), "列表展示不符");
  await page.screenshot({ path: "list.png", animations: "disabled" });
  const initial = page.waitForResponse(detail);
  await selected.click();
  await page.waitForURL(origin + "/evaluations/" + current.id);
  verifyData(await responseJson(await initial, marker), current);
  await verifyRows(page, current, marker);
  await download(page, current, "before.json");

  // 测试端模拟发布下一版，生产 API 始终只读。必须由用户可见的刷新按钮重新请求详情。
  const last = page.locator("#trial-" + revised.trials.at(-1).run_id);
  await last.locator(":scope > summary").click();
  await last.locator(pairSelector).getByText(/证据版本 1/).first().waitFor();
  fs.renameSync("revision.json", path.join("runs/.evaluations", current.id, "report.json"));
  const changed = page.waitForResponse(detail);
  await page.getByRole("button", { name: "刷新报告" }).click();
  verifyData(await responseJson(await changed, marker), revised);
  await last.locator(pairSelector).getByText(/重登后条件变化/).first().waitFor();
  ensure(await last.getAttribute("open") !== null, "刷新后已展开的试次丢失");
  await verifyRows(page, revised, marker);
  await download(page, revised, "after.json");
  const example = current.trials.find(/* 截图优先展示主例和相邻行为不一致的候选。 */
    row => row.entry.behavior_pair.primary === "passed" && row.entry.behavior_pair.neighbor === "failed");
  const first = page.locator("#trial-" + (example || current.trials[0]).run_id);
  await first.locator(":scope > summary").click();
  await first.locator(pairSelector).waitFor();
  await page.locator(".evaluation-report").screenshot({ path: "detail.png", animations: "disabled" });
  await page.setViewportSize({ width: 390, height: 844 });
  const bounds = await first.locator(pairSelector).boundingBox();
  ensure(bounds && bounds.width > 0 && bounds.x >= 0 && bounds.x + bounds.width <= 391, "窄屏证据超出视口");
  await page.setViewportSize({ width: 1366, height: 900 });

  await page.locator("a.evaluation-back").click();
  await page.locator('a.evaluation-row[href="/evaluations/' + ordinary + '"]').click();
  await page.getByRole("heading", { name: "普通报告" }).waitFor();
  ensure(await page.locator(pairSelector).count() === 0 && await page.locator('a[href$="/behavior-pairs.json"]').count() === 0,
    "无行为证据的普通报告误展示新入口");
  return received;
}

/** 只允许访问 Python 测试宿主分配的回环端口。清理浏览器后写入计数回执，异常时不写成功标记。 */
async function main() {
  ensure(path.dirname(process.cwd()) === root && /^pair-ui-[\w-]+$/.test(path.basename(process.cwd())), "工作区未隔离");
  const port = Number(process.argv[2]);
  ensure(Number.isInteger(port) && port > 0 && port <= 65535, "端口异常");
  const fixture = JSON.parse(fs.readFileSync("expected.json", "utf8"));
  const origin = "http://127.0.0.1:" + port;
  const chrome = path.join(process.env.PROGRAMFILES, "Google/Chrome/Application/chrome.exe");
  const edge = path.join(process.env["PROGRAMFILES(X86)"] || process.env.PROGRAMFILES, "Microsoft/Edge/Application/msedge.exe");
  const browser = await playwright().chromium.launch({ executablePath: fs.existsSync(edge) ? edge : chrome,
    headless: true, chromiumSandbox: true, downloadsPath: path.resolve("downloads"), args: ["--disable-background-networking", "--disable-sync",
      "--disable-component-update", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"] });
  let blocked = 0; // 除临时文档被外部注入的脚本外，任何被拦截的越界请求均判失败。
  let externalResponses = 0; // 即使拦截逻辑遗漏，也不能收到外域响应。
  const foreignScripts = []; // 只在内存中与原始构建对照，不记录外域地址。
  let pageErrors = 0;
  try {
    const context = await browser.newContext({ acceptDownloads: true, serviceWorkers: "block", locale: "zh-CN",
      viewport: { width: 1366, height: 900 } });
    await context.route("**/*", /* 仅放行同一回环服务下的只读请求，任何越界请求使验收失败。 */ route => {
      const req = route.request();
      if (req.method() === "GET" && new URL(req.url()).origin === origin) return route.continue();
      if (req.method() === "GET" && req.resourceType() === "script" && new URL(req.url()).origin !== origin) {
        foreignScripts.push(req.url());
      } else {
        blocked++;
      }
      return route.abort();
    });
    context.on("response", /* 独立监测实际收到的 HTTP 响应，不允许任何外域脚本成功。 */ response => {
      if (new URL(response.url()).origin !== origin) externalResponses++;
    });
    const page = await context.newPage();
    page.setDefaultTimeout(6000);
    page.on("pageerror", /* 只计未捕获的页面异常和类型，不记录可能含数据的堆栈。 */ error => {
      pageErrors++;
      console.error("诊断 页面异常", error.name);
    });
    const received = await verify(page, origin, fixture);
    const built = fs.readFileSync(path.resolve(__dirname, "../../frontend/dist/index.html"), "utf8");
    // 部分本地环境在 HTML 响应中附加外域脚本。请求已一律拒绝，只允许可直接证明来自文档新增标签的情况。
    for (const url of foreignScripts) {
      const added = Array.from(received.matchAll(/<script\b[^>]*\bsrc=["']([^"']+)["']/gi)).some(
        /* 必须在入口文档新增标签中找到被拦截的精确地址。 */ match =>
          new URL(match[1], origin).href === url && !built.includes(match[1]));
      ensure(added && !built.includes(new URL(url).hostname), "页面构建或应用脚本发起了外部请求");
    }
    ensure(pageErrors === 0, "页面错误");
    ensure(blocked === 0, "越界请求");
    ensure(externalResponses === 0, "收到外部响应");
    ensure(context.pages().includes(page), "原页面意外关闭");
    for (const ui of context.pages()) {
      if (ui === page) continue;
      // Edge 下载时可自行打开内部下载窗口，不允许页面发起弹窗或导航到其他页面。
      const address = new URL(ui.url());
      ensure(address.protocol === "edge:" && address.hostname === "downloads-hub" && !await ui.opener(), "额外窗口");
    }
    await context.close();
  } finally {
    await browser.close();
  }
  fs.writeFileSync("checked.json", JSON.stringify({ rows: fixture.current.trials.length, downloads: 2,
    refreshed: true, ordinary: true, other_blocked: blocked, grades: true, private_fields: 0,
    injected_scripts_blocked: foreignScripts.length, external_responses: externalResponses }), { flag: "wx" });
}

main().catch(/* 报告中文断言或调用行号，浏览器异常不转发原始页面内容。 */ error => {
  const location = error.stack?.match(/check_ui\.cjs:(\d+)/g)?.slice(0, 3).join(" ") || "";
  const launchCode = error.message.match(/(?:exitCode=|reason=|spawn )[-\w]+/g)?.join(" ") || "";
  const message = /^[\u4e00-\u9fff、，]+$/.test(error.message) ? error.message :
    error.code === "EPERM" ? "浏览器进程权限不足" : "浏览器操作异常 " + error.name + " " + launchCode;
  console.error("验收失败", message, location);
  process.exitCode = 1;
});
