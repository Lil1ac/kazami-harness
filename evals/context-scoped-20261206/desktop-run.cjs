/** 用 AgentHarness 自己的桌面凭据服务启动本次固定 ECNU 评测，仅通过匿名管道传给同项目的指定子进程。 */
const { app } = require("electron");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { NativeService } = require("../../desktop/dist/native.js");

const root = path.resolve(__dirname, "../..");
const data = "D:/Codex/AgentHarness"; // 与打包桌面相同的数据目录和操作系统密钥分区。
const slot = "custom-ecnu-d56504b8f5244d3ef664cf86dd5a9cbaf263b0f0765716d6f9060b809d3c7a50"; // 官方 ECNU 预设的连接摘要。
app.setPath("userData", data);
app.setPath("sessionData", path.join(data, "chromium"));
app.disableHardwareAcceleration();

/** 不创建桌面窗口，原生凭据服务只执行该连接的读取操作。 */
function noWindow() { return undefined; }

/** 从已批准连接读取凭据并启动固定脚本；没有通用导出或自选目标，密钥不经过磁盘、参数和日志。 */
async function launch() {
  const key = await new NativeService(data, noWindow).readCredential("model", slot);
  if (!key) throw new Error("AgentHarness 未保存 ECNU 凭据");
  const probe = process.argv.includes("--probe"); // 只查官方目录，空请求不会推理，也不带认证头。
  const entry = probe ? "connectivity.py" : process.argv.includes("--resume-network") ? "recover_service.py" : "run.py";
  const args = entry === "run.py" ? ["live"] : probe ? process.argv.filter(v => ["--compare","--windows-check","--public"].includes(v))
    : process.argv.filter(v => ["--windows-route", "--defer-grading"].includes(v));
  const child = spawn(path.join(root, ".venv/Scripts/python.exe"), ["-B", path.join(__dirname, entry), ...args], {
    cwd: root, windowsHide: true, stdio: ["pipe", "inherit", "inherit"]
  });
  child.stdin.end(key + "\n");
  // 仅透传完成状态，两端均禁止输出凭据或响应正文。
  child.once("error", () => app.exit(2));
  child.once("exit", (code) => app.exit(code ?? 2));
}
/** 只输出预定义的故障类别，避免原生异常的详细内容进入日志。 */
function stopOnError(error) {
  const message = String(error?.message ?? "");
  const category = message.includes("未保存") ? "credential_missing"
    : /not a function|not available|不可用/.test(message) ? "native_service_unavailable"
    : /decrypt|encryption|解密/i.test(message) ? "native_decryption_failed" : "native_startup_error";
  console.error(category);
  app.exit(2);
}
app.whenReady().then(launch).catch(stopOnError);
