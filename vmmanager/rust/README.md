# VMmanager (Rust版)

`../app.py` (Flask) の Rust 再実装。フロント (templates / static / novnc) は
外置きで、バイナリと同じディレクトリ配下のものをそのまま配信する。
libvirt 操作は `virsh -c qemu:///system` 経由。

- ビルド: `cargo build --release --target x86_64-unknown-linux-musl`
- 起動: 配置先ディレクトリで `./vmmanager` (127.0.0.1:8090)
- 環境変数: `VMMANAGER_DIR` / `VMMANAGER_VM_DIR` / `CACHY_PRIMARY_HOME` /
  `CACHY_WORKSPACE` / `PORT` (既定 8090)
