// 隐藏的本地验收窗口与桌面凭据完全隔离。只接收临时服务端口与预期协议摘要。
const { app, BrowserWindow, session } = require("electron");
const path = require("node:path");
app.setPath("userData", path.join(process.cwd(), "profile"));
app.setPath("sessionData", path.join(process.cwd(), "cache"));
app.disableHardwareAcceleration();

/** 仅在本地版本页执行。用页面实际展示和导出数据双向核对，失败时抛出校验项名称。 */
async function verify() {
  const panel = document.querySelector('section[aria-label="单项开发对照"]');
  if (!panel) return null;
  const links = panel.querySelectorAll('a');
  const details = panel.querySelectorAll('details');
  if (panel.querySelector('[role=status]') && !links.length) {
    if (details.length || panel.querySelector('table')) throw Error("封存时出现逐项成绩");
    return { stage: "sealed", links: links.length };
  }
  if (links.length !== 3 || details.length !== 4) throw Error("缺少对照或导出");
  for (const item of details) item.querySelector('summary').click();
  const rows = panel.querySelectorAll('[aria-label="本批逐次证据"] tbody tr');
  const exports = {};
  for (const link of links) {
    const response = await fetch(link.href);
    if (!response.ok) throw Error("导出响应异常");
    exports[link.textContent] = await response.text();
  }
  const data = JSON.parse(exports.JSON);
  if (rows.length !== 48 || data.trials.length !== 48 || exports.CSV.trim().split("\n").length !== 49 ||
      !exports.Markdown.includes('C 对 H0') || data.trials.some(/* 逐个校验回执编号。 */ t =>
        !panel.textContent.includes(t.report))) throw Error("证据与实际导出不符");
  const groupRows = panel.querySelectorAll('[aria-label="本批分组成绩"] tbody tr');
  const costRows = panel.querySelectorAll('[aria-label="用量完整的配对变化"] tbody tr');
  if (groupRows.length !== 4 || costRows.length !== 3 || !data.effects) throw Error("分组或统计遗漏");
  for (const [i, group] of data.batches[0].groups.entries()) {
    if (groupRows[i].cells[1].textContent !== group.delivered + "/12" ||
        groupRows[i].cells[2].textContent !== group.resolved + "/12") throw Error("展示分母不一致");
  }
  return { stage: "complete", rows: rows.length, protocol: data.protocol, links: links.length };
}

/** 只连接启动器创建的本机服务，禁止打开其他窗口。通过时返回正常状态码，异常交由最外层处理。 */
async function check() {
  const port = Number(process.argv[2]); // 本机临时端口。
  if (!Number.isInteger(port) || port <= 0 || port > 65535) throw Error("端口异常");
  const origin = "http://127.0.0.1:" + port;
  await app.whenReady();
  session.defaultSession.webRequest.onBeforeRequest(/* 限定本机只读页面与静态资源。 */ (r, cb) =>
    cb({ cancel: r.method !== "GET" || !r.url.startsWith(origin + "/") }));
  const w = new BrowserWindow({ show: false, width: 1366, height: 900,
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true, backgroundThrottling: false } });
  w.webContents.setWindowOpenHandler(/* 拒绝弹出新窗口。 */ () => ({ action: "deny" }));
  await w.loadURL(origin + "/evaluations?versions");
  for (let i = 0; i < 60; i++) {
    const result = await w.webContents.executeJavaScript("(" + verify.toString() + ")()");
    if (result) {
      if (result.stage === "complete" && result.protocol !== process.argv[3]) throw Error("协议不符");
      // Windows 的无控制台进程不可靠地转发标准输出，使用临时目录的显式回执。
      require("node:fs").writeFileSync("checked.json", JSON.stringify(result), {flag: "wx"});
      return;
    }
    await new Promise(/* 等待实际组件挂载。 */ resolve => setTimeout(resolve, 250));
  }
  throw Error("版本页未加载");
}

check().then(/* 正常结束本次验收。 */ () => app.exit(0)).catch(/* 只输出校验项。 */ e => {
  console.error(e.message);
  app.exit(1);
});

