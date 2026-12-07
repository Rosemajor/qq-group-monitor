# 插件目录

消息台的插件 = 一个文件夹 + 一份 manifest，界面跑在沙箱 iframe 里，数据只能走宿主按权限放行的桥。
放进来之后刷新页面（或重开 `open-console.bat`）即生效，不用改消息台本体代码。

## 目录结构

```
plugins/
  <插件id>/
    manifest.json   必需
    index.html      必需（视图入口）
    其它 js/css/图片  可选，用相对路径引用
```

## manifest.json

```json
{
  "id": "com.example.myplugin",
  "name": "显示名",
  "version": "1.0.0",
  "description": "一句话说明",
  "permissions": ["hits"],
  "contributes": { "views": [{ "id": "main", "label": "侧栏里显示的名字" }] }
}
```

- `id` 建议用反域名；文件夹名与 id 一致最省心。
- `contributes.views` 每项会在消息台侧栏生成一个导航项，点开后加载本插件的 `index.html`。
- 停用/启用在「设置 → 插件」里切，状态记在 `work/plugins.json`。

## 权限与桥方法

插件页面是 opaque origin 的沙箱 iframe（`sandbox="allow-scripts"`），**不能**直接 fetch 宿主接口，
只能 `parent.postMessage({qq:1, id, method, params}, '*')`，宿主代打 `/api/bridge` 并把结果 postMessage 回来。
每次调用都会校验 manifest 的 `permissions`，没声明就直接拒。

| 桥方法 | 需要的权限 | 返回 |
|---|---|---|
| `status` | status | 监控状态（最后轮询、落后秒数、今日精品…） |
| `hits` | hits | 精品命中列表，params: group/days/min/q/offset |
| `stream` | stream | 某群消息流，params: code(必填)/days/onlyHits/offset |
| `groups` | groups | 监控群列表 |
| `funnel` | funnel | 漏斗统计与 24 小时产出 |
| `skills` | skills | 技能清单 |
| `config.get` | config.read | 当前监控配置 |
| `config.set` | config.write | 保存监控配置（params 即配置字段） |

调用模板（照抄示例插件 `com.qqmonitor.hotwords/index.html` 的 SDK 段即可）：

```js
const rows = await qq('hits', { q: '显卡', days: 30, min: 0 });
```

## 样式

插件页可以直接 `<link rel="stylesheet" href="/ct-kit.css">` 和 `/app.css`，
复用消息台的 `.ct-*` 组件与主题变量；宿主会把当前主题以 `?theme=dark|light` 传进来，
照示例插件第一行 JS 设到 `<html data-theme>` 上即可跟色。

## 安全边界

- iframe 无 `allow-same-origin`：读不到宿主的 DOM、localStorage、cookie。
- 桥只暴露上表方法，全部只读，除 `config.set` 外不写任何东西。
- 静态文件服务做了路径穿越校验，只能读到自己插件目录内的文件。
