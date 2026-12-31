# moonlator-driver-catalog

moonlator 的远程驱动目录。内容由 `mihsian77/Emubox` 的 `data/driver-registry.json` 生成，只收录能在 GitHub Releases 直接下载、带固定 SHA-256 且通过驱动包结构校验的条目。

## 文件

- `data/emubox-drivers.json`：App 拉取的驱动目录，条目含下载直链、SHA-256、GPU 型号/架构与成熟度。仅接受 `https://github.com/` 下的地址。
- `data/source-profiles.json`：Emubox 来源说明（兼容性、注意事项）。
- `data/catalog.json`：清单，记录生成时间、上游 commit、条目数量与文件 SHA-256，供人工核对。

## 更新方式

GitHub Actions 每天定时（04:17 UTC）运行，也可手动触发 `Update driver catalog` 工作流。脚本从 Emubox 读取注册表和来源说明，抓取最新 release 资产并校验包内 `meta.json`、库名和主库类型；OpenGL 库、链接 glibc 的非 Android 包会被跳过，相同 SHA-256 的包只保留一个来源。数据没有变化时不产生提交。

首次启用前需要在仓库 Secrets 添加 `CATALOG_GITHUB_TOKEN`：只读公开仓库权限的 GitHub token，用于查询各仓库的 release API。未配置时工作流会直接报错退出。

## 本地生成

```bash
GITHUB_TOKEN=... python3 tools/gen_emubox_drivers.py \
  --registry https://raw.githubusercontent.com/mihsian77/Emubox/main/data/driver-registry.json \
  --profiles https://raw.githubusercontent.com/mihsian77/Emubox/main/app/src/main/assets/source-profiles.json \
  --out data/emubox-drivers.json \
  --profiles-out data/source-profiles.json \
  --manifest data/catalog.json
```

App 侧固定读取 `https://raw.githubusercontent.com/mihsian77/moonlator-driver-catalog/main/data/emubox-drivers.json`；缓存过期或离线时回落到 APK 内置目录。
