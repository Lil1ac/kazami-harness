import { createContext, useContext, useEffect, useLayoutEffect, useState } from 'react';
import type { ReactNode } from 'react';
import { ConfigProvider, theme as antdTheme } from 'antd';
import { DesktopOutlined, MoonOutlined, SunOutlined } from '@ant-design/icons';
import zhCN from 'antd/locale/zh_CN';

// 每项依次为浅色与深色。页面、Ant Design 控件和挂在 body 下的浮层都从同一色板取值。
const palette = {
  '--text': ['#202333', '#eff0f6'], // 主标题与正文。
  '--muted': ['#586075', '#b0b5c8'], // 元数据、次级操作。
  '--subtle': ['#687086', '#a2a8bc'], // 辅助标签，在浅底和石墨底上均可阅读。
  '--canvas': ['#f7f8fc', '#14151b'], // 工作区背景。
  '--surface': ['#ffffff', '#1d1f28'], // 输入区、列表、对话框。
  '--sidebar': ['#eff1f7', '#191b23'], // 常驻导航及移动菜单。
  '--raised': ['#f5f6fa', '#262934'], // 轻微凸起的控件与表头。
  '--hover': ['#e4e7f1', '#303441'], // 次要控件的悬停反馈。
  '--line': ['#e2e5ee', '#333744'], // 内容分隔。
  '--strong-line': ['#c9cfdc', '#51586a'], // 控件轮廓。
  '--accent': ['#5745c9', '#bdb1ff'], // 链接、焦点和当前选项。
  '--accent-soft': ['#ece9ff', '#343052'], // 选中背景。
  '--primary-fill': ['#604ed1', '#b2a5ff'], // 主按钮实底。
  '--on-primary': ['#ffffff', '#211944'], // 主按钮文字。
  '--success': ['#216b51', '#83d7ab'], // 成功或可用。
  '--success-soft': ['#e2f3e9', '#223c32'], // 成功提示底色。
  '--danger': ['#a4384a', '#ff9ba7'], // 失败或风险操作。
  '--danger-soft': ['#fbe8eb', '#432b34'], // 错误提示底色。
  '--warning': ['#805814', '#edc377'], // 等待或需人工介入。
  '--warning-soft': ['#faf0d7', '#413724'], // 等待提示底色。
  '--code-bg': ['#f0f2f7', '#171a22'], // 日志与代码底板。
  '--shadow': ['0 2px 4px #28244d08, 0 10px 32px #28244d0c', '0 3px 6px #0002, 0 10px 32px #0003'], // 输入和浮层。
  '--shadow-panel': ['0 1px 3px #23203d08, 0 4px 14px #23203d04', '0 2px 8px #0002'], // 静态内容面板的轻投影。
} as const;

/** 外观偏好；system 随系统实时变化，显式选项跨刷新保存在当前浏览器。 */
type ThemePreference = 'system' | 'light' | 'dark';
/** 全站外观上下文，修改仅影响本机显示，不改变任务配置。 */
interface ThemeState {
  preference: ThemePreference; // 用户选择，初始为 system。
  setPreference: (value: ThemePreference) => void; // 切换并保存外观。
}
const ThemeContext = createContext<ThemeState>({
  preference: 'system',
  setPreference: /* 独立组件测试缺省不持久化。 */ () => undefined,
});

/** 读取本地外观；存储不可用或值非法时返回跟随系统，不阻断工作台。 */
function readPreference(): ThemePreference {
  try {
    const value = localStorage.getItem('harness.appearance');
    return value === 'light' || value === 'dark' ? value : 'system';
  } catch {
    return 'system';
  }
}

/** 为 children 提供同步的 CSS 与 Ant Design 主题；返回界面，卸载清理系统订阅。 */
export function ThemeProvider({ children }: { children: ReactNode }) {
  const [preference, setPreference] = useState<ThemePreference>(readPreference);
  const [systemDark, setSystemDark] = useState(
    /* 首帧匹配系统，避免明暗闪烁。 */ () =>
      window.matchMedia('(prefers-color-scheme: dark)').matches,
  );
  const dark = preference === 'dark' || (preference === 'system' && systemDark);
  const scheme = dark ? 1 : 0; // 两套主题共享语义与组件结构。
  useLayoutEffect(
    /* 首次绘制前同步外观，CSS 和弹层使用同一色板。 */ () => {
      document.documentElement.dataset.theme = dark ? 'dark' : 'light';
      document.documentElement.style.colorScheme = dark ? 'dark' : 'light';
      for (const [name, values] of Object.entries(palette)) {
        document.documentElement.style.setProperty(name, values[scheme]);
      }
      document.querySelector('meta[name="theme-color"]')?.setAttribute('content', palette['--sidebar'][scheme]);
      try {
        localStorage.setItem('harness.appearance', preference);
      } catch {
        /* 隐私模式仍可在本次页面切换。 */
      }
    },
    [preference, dark, scheme],
  );
  useEffect(
    /* 系统模式变化立即更新，不重建路由或输入草稿。 */ () => {
      const media = window.matchMedia('(prefers-color-scheme: dark)');
      /** 接收系统颜色变化；event 为当前媒体状态，返回 void。 */
      function update(event: MediaQueryListEvent): void {
        setSystemDark(event.matches);
      }
      media.addEventListener('change', update);
      return /* 释放当前媒体监听。 */ () => media.removeEventListener('change', update);
    },
    [],
  );
  return (
    <ThemeContext.Provider value={{ preference, setPreference }}>
      <ConfigProvider
        locale={zhCN}
        theme={{
          algorithm: dark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
          token: {
            colorPrimary: palette['--primary-fill'][scheme],
            colorInfo: palette['--accent'][scheme],
            colorSuccess: palette['--success'][scheme],
            colorWarning: palette['--warning'][scheme],
            colorError: palette['--danger'][scheme],
            colorText: palette['--text'][scheme],
            colorTextSecondary: palette['--muted'][scheme],
            colorTextPlaceholder: palette['--subtle'][scheme],
            colorBgBase: palette['--canvas'][scheme],
            colorBgContainer: palette['--surface'][scheme],
            colorBgElevated: palette['--surface'][scheme],
            colorBorder: palette['--strong-line'][scheme],
            colorBorderSecondary: palette['--line'][scheme],
            colorSplit: palette['--line'][scheme], // 菜单和分页延续内容区的细分隔。
            colorBgLayout: palette['--canvas'][scheme],
            colorFillAlter: palette['--raised'][scheme],
            colorPrimaryBg: palette['--accent-soft'][scheme],
            colorLink: palette['--accent'][scheme],
            borderRadius: 9,
            borderRadiusLG: 14,
            borderRadiusSM: 7,
            controlHeight: 36,
            controlHeightSM: 28,
            fontSize: 14,
            fontFamily: '"Segoe UI Variable Text", "Segoe UI", "PingFang SC", "Microsoft YaHei UI", sans-serif',
          },
          components: {
            Button: { primaryShadow: 'none', defaultShadow: 'none', primaryColor: palette['--on-primary'][scheme], fontWeight: 500 },
            Tabs: { horizontalItemGutter: 22, itemSelectedColor: palette['--accent'][scheme] },
            Select: { optionSelectedBg: palette['--accent-soft'][scheme], optionHeight: 34 },
            Form: { labelColor: palette['--text'][scheme], labelFontSize: 13 },
            Table: { headerBg: palette['--raised'][scheme], rowHoverBg: palette['--raised'][scheme] },
            Segmented: { trackBg: palette['--raised'][scheme], itemSelectedColor: palette['--accent'][scheme] },
            Modal: { paddingContentHorizontalLG: 24 },
          },
        }}
      >
        {children}
      </ConfigProvider>
    </ThemeContext.Provider>
  );
}

/** 返回侧栏外观分段控件；按钮直接设置浅色、深色或系统偏好，不请求后端。 */
export function ThemeToggle() {
  const { preference, setPreference } = useContext(ThemeContext);
  const choices: { key: ThemePreference; label: string; icon: ReactNode }[] = [
    { key: 'light', label: '浅色', icon: <SunOutlined aria-hidden /> },
    { key: 'dark', label: '深色', icon: <MoonOutlined aria-hidden /> },
    { key: 'system', label: '跟随系统', icon: <DesktopOutlined aria-hidden /> },
  ]; // 固定三种显示偏好，与本地保存值一一对应。
  return (
    <div className="appearance-control">
      <span>外观</span>
      <div className="appearance-options" role="group" aria-label="外观">
        {choices.map(
          /* 显式按钮支持键盘操作，选中态与本地偏好保持一致。 */ (choice) => (
            <button
              key={choice.key}
              type="button"
              title={choice.label}
              aria-label={choice.label}
              aria-pressed={preference === choice.key}
              onClick={/* 仅更改显示偏好，不影响正在执行的任务。 */ () => setPreference(choice.key)}
            >
              {choice.icon}
            </button>
          ),
        )}
      </div>
    </div>
  );
}
