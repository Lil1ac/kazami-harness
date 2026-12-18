// 只允许项目已绑定的 ECNU 官方连接；原生凭据只经子进程匿名管道传递。
const { app } = require('electron');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { spawn } = require('node:child_process');
const root = path.resolve(__dirname, '..'); // 本地 Kazami 仓库。
const home = 'D:/Codex/AgentHarness'; // 已配置的桌面服务目录，不产生第二份凭据。
const desktop = path.join(root, '.runtime/rsi-v1/desktop'); // 独立快照不受前端重新构建影响。
// 只信任预检前的本地桌面连接实现，禁止意外载入新编译产物。
for (const [name, hash] of Object.entries({
  'native.js':'a9e5e43d2184263905e71c0b6ccef700eaaf4e93addbcecfaa7b850d751b895f',
  'files.js':'af5a011391edebac281e69e1ea7c0c00b95fee1e253540f717021e5c9af721cb',
  'protocol.js':'d9199c3cdfae704c366e03e9808fae5bd273e8aa94c763bc15b706bf3c9891dc',
})) {
  if (createHash('sha256').update(require('node:fs').readFileSync(path.join(desktop,name))).digest('hex')!==hash) throw new Error('连接实现变化');
}
const { NativeService } = require(path.join(desktop, 'native.js'));
const dataset = process.argv[2]; // 仅限已登记的两个实验。
const stage = process.argv[3]; // 本次需要执行的阶段。
app.disableHardwareAcceleration();
app.setPath('userData', home);
app.setPath('sessionData', path.join(home, 'chromium'));

/** 按 model_selection.py 的标准 JSON 格式推导 ECNU 官方地址对应的槽位，只读此连接。 */
function binding() {
  const fields = '["https://chat.ecnu.edu.cn/open/api/v1", "bearer", "CHATECNU_API_KEY", ""]';
  return 'custom-ecnu-' + createHash('sha256').update(fields).digest('hex');
}

/** 实验筛选、凭据读取和启动；成功返回后由子进程退出事件回传状态。 */
async function launch() {
  const valid = { 'rsi-v1': ['dev','formal','ablation'], 'pr-review-v1': ['dev','formal','calibrate'] };
  if (!Object.hasOwn(valid, dataset) || !valid[dataset].includes(stage)) throw new Error('未登记的实验');
  await app.whenReady();
  const service = new NativeService(home, /* 离线实验不打开桌面窗口。 */ () => undefined);
  const value = await service.readCredential('model', binding());
  if (!value) throw new Error('ECNU 服务未绑定');
  const program = path.join(root, 'evals', dataset, 'dispatch.py');
  const child = spawn(path.join(root, '.venv/Scripts/python.exe'), ['-I', '-B', '-X', 'utf8', '-u', program, stage], {
    cwd: root, windowsHide: true, stdio: ['pipe', 'inherit', 'inherit'],
  });
  child.stdin.on('error', /* 调度器启动失败时禁止回显管道内容。 */ () => undefined);
  child.on('error', /* 无法启动时通知宿主。 */ () => app.exit(2));
  child.on('exit', /* 将已验证调度结果原样返回。 */ code => app.exit(code ?? 2));
  child.stdin.end(value);
}
launch().catch(/* 不输出宿主异常中的任何连接参数。 */ error => {
  console.error('本机模型服务不可用', error.name);
  app.exit(2);
});
