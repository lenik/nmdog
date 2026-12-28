# nmdog

`nmdog` 是一个 NetworkManager 连接看门狗。它记录应当保持在线的连接，
当这些连接掉线（例如被运维脚本误操作 down 掉）时及时将其拉回。

## 用法

```bash
# 保存当前在线的连接
nmdog save > connections.json
nmdog save -o connections.json --type ethernet --device 'eth*'

# 一次性拉起已保存的连接
cat connections.json | sudo nmdog load
sudo nmdog load connections.json

# 持续监控
sudo nmdog watch --interval 10s --max-tries 5 connections.json
```

### save

默认只保存由 NetworkManager 管理且当前在线的连接，跳过 loopback 和外部管理的连接。

- `-o, --output FILE` 写入 FILE，而不是标准输出
- `-c, --name PATTERN` / `-x, --exclude PATTERN` 按名称通配符包含或排除
- `-u, --uuid UUID` 按 UUID 选择
- `-t, --type TYPE` 按类型过滤（`ethernet`、`wifi`、`bridge` 等）
- `-d, --device PATTERN` 按设备通配符过滤
- `-a, --all` 包含未激活的连接
- `--external` 包含 loopback 和外部管理的连接
- `--autoconnect` 只保存启用了自动连接的连接
- `--check TARGET` 为保存的连接记录健康检查

### load

从 FILE 或标准输入读取快照，拉起其中掉线的连接。
`--force` 会重新激活已经在线的连接。

### watch

- `-i, --interval TIME` 检查间隔（默认 `10s`）
- `-m, --max-tries N` 每次故障的最大恢复次数，`0` 表示不限（默认 `5`）
- `-F, --fault-threshold N` 连续多少次检测到掉线后才恢复（默认 `2`）
- `-c, --cooldown TIME` 放弃后等待多久再重试（默认 `5m`）
- `--check TARGET` 健康检查：`gateway`、要 ping 的主机，或 `tcp://HOST:PORT`
- `--check-timeout TIME` 每次健康检查的超时时间（默认 `2s`）
- `--debounce TIME` 收到 NetworkManager 事件后的等待时间（默认 `2s`）
- `--no-monitor` 只轮询，不监听 `nmcli monitor`
- `--once` 只执行一轮检查后退出

`watch` 会响应 `nmcli monitor` 事件，并按 `--interval` 轮询作为兜底。
健康检查默认关闭；检查失败时会重新激活该连接。快照条目也可以自带 `"check"` 字段。

`load` 和 `watch` 还支持 `--dry-run`、`--timeout`、`--no-restart-nm`
和 `--no-enable-networking`。

如果同一设备上已有其他活动连接，nmdog 默认不处理 Wi-Fi 设备，其他设备则会被接管。
`--skip-busy` 对所有被占用的设备都不处理，`--takeover` 则全部接管。

## systemd 服务

每个快照对应一个 `nmdog@NAME.service` 实例，直接监控原快照文件。

```bash
nmdog save > /srv/office.json
sudo nmdog install /srv/office.json   # 启用服务
sudo nmdog up /srv/office.json        # 启动
nmdog status                          # 查看服务和连接状态
sudo nmdog down /srv/office.json      # 停止
sudo nmdog remove /srv/office.json    # 停止并禁用
```

省略 `FILE` 时作用于所有 nmdog 服务。`nmdog install --now FILE` 会在安装后立即启动，
`--copy` 会把快照复制到 `/etc/nmdog`，`--force` 会替换同名服务。
`remove` 会保留快照文件。`nmdog status --json` 输出机器可读的结果。

### 维护

```bash
sudo nmdog pause 30m -r "交换机升级"   # 暂停所有监控 30 分钟
sudo nmdog pause /srv/office.json      # 暂停单个监控，直到手动恢复
sudo nmdog resume
```

公共选项在 `/etc/default/nmdog` 中配置（`NMDOG_OPTS`），单个服务的选项放在
`/etc/nmdog/NAME.conf`。快照文件变化时服务会自动重新加载。
查看日志：`journalctl -u 'nmdog@*' -f`。

## 仓库结构

- `src/` - Python 源码（命令行 `nmdog.py`、核心逻辑 `nmdog_core.py`、看门狗 `nmdog_watch.py`、暂停 `nmdog_pause.py`、systemd 控制 `nmdog_service.py`）
- `data/` - systemd 单元与默认服务配置
- `tests/` - Python 单元测试（`unittest`）
- `debian/` - Debian 打包元数据
- `po/` - gettext 翻译目录
- `man/` - AsciiDoc man 页源文件（`man/*.adoc`）
- `meson.build` - 安装、测试与辅助目标

## 构建与测试

### 构建依赖（Debian 示例）

```bash
sudo apt install meson ninja-build python3 gettext asciidoctor
```

### 配置并构建

使用绝对构建目录 `/build`：

```bash
meson setup /build
ninja -C /build
```

### 运行测试

```bash
meson test -C /build
```

Meson 通过 `python3 -m unittest discover` 执行 `tests/test_*.py`。

在 Docker 中使用真实的 NetworkManager 和 systemd 运行集成测试：

```bash
tests/integration/run.sh /build
```

## i18n（gettext）

`nmdog` 使用 `po/` 下的 gettext 翻译文件（`*.po` 与生成的 `.mo` 文件）。

- 安装后运行时从系统 locale 目录加载翻译。
- 开发态运行（`/build/nmdog`）若存在 `/build/po`，会优先使用项目内翻译资源。

### 同步翻译词条

使用 `posync` 从当前源码字符串同步词条：

```bash
ninja -C /build posync
```

`posync` 会：

- 为 `po/LINGUAS` 中每种语言补齐缺失消息
- 移除源码中已不再使用的废弃消息

### 构建翻译文件

```bash
ninja -C /build
```

### 快速测试语言

建议优先使用 `LANGUAGE=<lang>`，在开发环境中选择更稳定：

```bash
LANGUAGE=ja /build/nmdog -h
LANGUAGE=zh_CN /build/nmdog -h
```

`LANG=<lang>.<encoding>` 是否生效取决于系统是否已生成对应 locale。

## 安装 / 符号链接辅助命令

常规安装：

```bash
meson install -C /build
```

调试符号链接工作流（在已配置的安装前缀下）：

```bash
ninja -C /build install-symlinks
ninja -C /build uninstall-symlinks
```

## Debian 打包

```bash
dpkg-buildpackage -us -uc
```

## 许可证

Copyright (C) 2026 Lenik <nmdog@bodz.net>

采用 **AGPL-3.0-or-later** 许可。  
本项目明确反对 AI 剥削与 AI 霸权，反对无脑 MIT 式许可证和政治愚蠢的 BSD 式许可证。  
完整文本及项目补充条款见 `LICENSE`。
