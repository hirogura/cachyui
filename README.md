# cachy-UI

Webベースの CachyOS 管理ツール。Tailscale 内の HTTPS 経由でアクセスします。
[serv-UI](https://github.com/hirogura/servui) (Ubuntu/GRUB/apt) を CachyOS (Limine/pacman) 用に移植したものです。

現在のバージョン: **v.7.1.0**

## v.7.1.0 の主な変更点

- VMmanager Rust版で url_for のURLがエスケープされCSS/JSが読み込めず
  画面が白くなる問題を修正。

## v.7.0.9 の主な変更点

- VMmanager サーバーを Rust 化（フロント外置き）。install / sync は GitHub
  Releases の musl 静的バイナリを優先取得し、venv 構築を省略する。

## v.7.0.8 の主な変更点

- 本体アップデート (selfupdate) で、セットアップ完了後・本体再起動前に同梱3アプリ (selfcode / EasyLXD / selfEx) の sync スクリプトを順に自動実行するようになりました。未インストールのアプリはスキップし、sync に失敗しても本体アップデートは完了扱いで続行します。各アプリの結果 (成功 / スキップ / 失敗) はアップデートのログとステータス API (`bundled_sync`) に残り、完了時の画面表示にも出ます。setup.sh 側の同梱同期と二重に実行しないよう、setup.sh に `--skip-bundled-sync` オプションを追加しました (手動で setup.sh を実行した場合は従来通り全同梱アプリを同期します)。

## v.7.0.7 の主な変更点

- sync スクリプト3本 (sync-selfcode.sh / sync-easylxd.sh / sync-selfex.sh) が、GitHub Releases の musl バイナリを優先取得するようになりました。現在のバージョンに対応するタグを先に試し、無ければ latest を試します。sha256 ファイルも取得して検証し、不一致の場合はそのバイナリを使いません。取得できない場合のみ従来の cargo build にフォールバックするため、cargo / musl-gcc が無いPCでも各アプリの更新だけで Rust 版へ移行できます。取得先は CACHYUI_RELEASE_REPO / CACHYUI_RELEASE_TAG で上書きでき、上書き時はそのタグのみ試します。

## v.7.0.6 の主な変更点

- sync スクリプト3本 (sync-selfcode.sh / sync-easylxd.sh / sync-selfex.sh) が、既存インストールの systemd unit が Node 版 (ExecStart が node .../server.js) のままの場合に、再起動前に Rust バイナリ起動へ自動で書き換えるようになりました (旧 unit は .bak-node にバックアップ)。別PCで cachy-UI をアップデートして各アプリの更新を実行するだけで、既存インストールも Rust 版へ移行します。既に Rust 版の unit はそのままです。

## v.7.0.5 の主な変更点

- selfcode / EasyLXD / selfEx の Rust バイナリを musl 静的リンクにしました。glibc のバージョンに依存しない単一バイナリになり、sync スクリプトは musl ターゲットでビルドします (musl-gcc が必要)。
- install スクリプト3本 (selfcode / EasyLXD / selfEx) を Rust 版対応にしました。Node / npm / node-pty の導入をやめ、GitHub Releases の musl バイナリを取得し、取得できない場合は cargo build にフォールバックします。selfcode の monaco/xterm は npm レジストリの tarball を直接取得します。
- GitHub Actions ワークフロー (release-binaries) を追加しました。タグ push (v*) または手動実行で3アプリの musl バイナリをビルドして Release に添付します。

## v.7.0.4 の主な変更点

- selfEx のサーバーを Node.js から Rust に書き換えました (selfex/rust/)。フロント (public/) は外置きでディスクから配信するため、フロント修正は再ビルド不要です。API・設定値 (server.js 生成物からの引き継ぎ) は互換で、Node / npm / node-pty が不要になりました。sync-selfex.sh は反映先で cargo build --release してバイナリを配置します。

## v.7.0.3 の主な変更点

- EasyLXD のサーバーを Node.js から Rust に書き換えました (easylxd/rust/)。フロント (public/) は外置きでディスクから配信するため、フロント修正は再ビルド不要です。API・apps.json の形式は互換で、既存の LXD コンテナには影響しません。sync-easylxd.sh は反映先で cargo build --release してバイナリを配置します。

## v.7.0.2 の主な変更点

- selfcode のサーバーを Node.js から Rust に書き換えました (selfcode/rust/)。フロント (public/ と monaco/xterm) は外置きでディスクから配信するため、フロント修正は再ビルド不要です。Node / npm / node-pty が不要になり、CachyOS のアップデートで npm まわりが壊れて起動できなくなる問題を避けられます。sync-selfcode.sh は反映先で cargo build --release してバイナリを配置します。

## v.7.0.1 の主な変更点

- selfcode 初回起動時の最小幅指定にエディタ (130px) も追加しました。メモ (280px) と合わせて、初回はエディタとメモが最小幅で開きます。

## v.7.0.0 の主な変更点

- selfcode の初回起動時 (表示状態の保存がまだ無い場合) は、エクスプローラ / エディタ / ターミナル / GitHub / メモ の全パネルを開いた状態で表示するようになりました。メモパネルはドラッグで狭くできる最小幅 (280px) です。2回目以降は保持した設定通りに復元します。

## v.6.9.4 の主な変更点

- 「リモート操作」タブの「VNCで接続」カードで、「半角/全角」ボタンの右に「スクリーンショット」ボタンを追加しました。押すと VNC 画面 (iframe 内の noVNC 描画 canvas) をこのPCの実画面の解像度のまま PNG 画像としてダウンロード保存します (ファイル名は `screenshot-YYYYMMDD-HHMMSS.png`)。接続中のみ有効です。

## v.6.9.3 の主な変更点

- 「リモート操作」タブの「VNCで接続」カードで、「全画面」ボタンの左に「半角/全角」ボタンを追加しました。押すと半角/全角キー (XK_Zenkaku_Hankaku、物理キー名 `Backquote` 併記) を iframe 内の noVNC 経由でこのPCへ送信し、フォーカスを VNC 画面へ戻します。接続中のみ有効です。あわせて同梱 noVNC の `vnc.html` が `window.UI` を公開し、親フレームから `UI.rfb.sendKey()` を呼べるようにしました。

## v.6.9.2 の主な変更点

- VM Manager 詳細画面の VNC コンソールにある「クリップボード」ボタンを「スクリーンショット」ボタンに置き換えました。押すと VNC 画面 (noVNC の描画 canvas) をゲスト画面の実解像度のまま PNG 画像としてダウンロード保存します (ファイル名は `<VM名>-YYYYMMDD-HHMMSS.png`)。クリップボード送信は standalone コンソール画面 (`/vm/<name>/console`) 側に残しています。

## v.6.9.1 の主な変更点

- LXD/sqlite 互換ガード: sqlite 3.55.0 へ更新すると LXD (dqlite 1.18.8 以前) が WAL 書き込みの assertion でクラッシュし、ガードが旧 sqlite へ戻す、という繰り返しが更新のたびに起きていました。根本原因は dqlite 側 (Incus 側の cowsql は 1.15.10 で修正済み) のため、cachy-UI の更新経路 (Cachy-Update ターミナル・一括更新・全パッケージ更新・sqlite 単体更新・アップデートショートカット・setup.sh / install.sh のシステム更新) では、同期後に互換ガード (`simdjson-node-guard.sh --ignore-args`) で判定し、既知の壊れた組み合わせの場合だけその回の更新から sqlite を除外するようにしました。恒常的な IgnorePkg は設定しません。dqlite か sqlite の版が変われば一度だけ再試行し、成功すれば通常更新に戻り、失敗すればその組み合わせを記録して次回以降は除外します (状態は `/var/lib/cachyui/lxd-sqlite-guard.state`)。あわせて、フック経由と更新末尾の直接実行でガードが二重に走って競合する問題を flock による直列化と直近の起動確認済みスキップで修正しました。UI を経由しない更新では従来どおりフックの自動復旧が効きます。

## v.6.9.0 の主な変更点

- cachy-UI本体: 外部サイトからの操作（CSRF）を防ぐため、変更系HTTPリクエストとWebSocket接続（ターミナル・各アプリ中継）でOrigin／Sec-Fetch-Siteを確認し、クロスサイト接続を拒否するミドルウェアを追加しました。同梱アプリ（selfEx・selfcode・EasyLXD・VM Manager）への中継も同一オリジン経由のためまとめて守られます。
- あわせて同梱アプリ全体のチェック結果を反映した版です（Disk Manager v.1.0.1／EasyLXD v3.1.1／selfEx v.2.6.7／selfcode v.4.7.1）。

## v.6.8.11 の主な変更点

- EasyLXD (v3.1.1): 外部サイトからの操作（CSRF）を防ぐため、POST等の変更系リクエストとターミナルのWebSocket接続でOrigin／Sec-Fetch-Siteを確認し、クロスサイト接続を拒否するようにしました。

## v.6.8.10 の主な変更点

- Disk Manager (v.1.0.1): 外部サイトからの操作（CSRF）を防ぐため、CORS全許可ヘッダを削除し、POST時にOrigin／Sec-Fetch-Siteを確認してクロスサイトPOSTを拒否するようにしました。

## v.6.8.9 の主な変更点

- selfEx (v.2.6.7): ペイン間ドラッグ中の引っかかりを軽減しました。子要素への遷移でドロップ先ハイライトが点滅しないよう dragleave の判定を修正し、ドラッグ中は項目の遷移アニメーションを停止します。

## v.6.8.8 の主な変更点

- selfEx (v.2.6.6): 2分割表示時に、下ペインにもフォルダツリー (デバイス・お気に入り含む) を表示するようにしました。上下ペインのツリーは展開状態・現在位置が独立し、それぞれのペインを移動できます。ツリー幅の変更は上下で連動します。

## v.6.8.7 の主な変更点

- selfEx (v.2.6.5): OnlyOffice 用 Docker ブリッジ待ち受けを、文書取得 (`GET /api/view`) とコールバック (`POST /api/onlyoffice/callback`) の2経路だけに制限しました。コンテナから認証なしで全APIに届く状態を解消します。

## v.6.8.6 の主な変更点

- selfcode (v.4.7.1): GitHub トークンの保存ファイル (`selfcode-github.json`) を所有者のみ読み書き可能な権限 (0600) で保存するようにしました。

## v.6.8.5 の主な変更点

- VM Manager のサイドバー用VM一覧取得を2秒キャッシュし、画面描画のたびに libvirt 接続と全VMの定義XMLパースが走らないようにしました。
- VNC / SPICE の待ち受けアドレスのデフォルトを `0.0.0.0` から `127.0.0.1` に変更しました (新規作成・編集の定義XML生成と詳細画面の初期値)。明示的に設定済みの値はそのまま保持されます。LAN内の他端末から直接コンソールへ接続したい場合は、詳細画面で待ち受けアドレスを明示してください。

## v.6.8.4 の主な変更点

- VM Manager 詳細画面のボタン配置を変更し、「スタンバイ」を「再開」の右隣へ移動しました (再開 / スタンバイ / スタンバイ復帰 の並び)。

## v.6.8.3 の主な変更点

- VM Manager の定義XML生成 (新規作成・編集) に QEMU ゲストエージェント用チャネル (`org.qemu.guest_agent.0`) を常に追加するようにしました。ゲストに qemu-guest-agent が入っていれば「スタンバイ」ボタン (dompmsuspend) などのゲスト連携が使えます。既存VMは設定を保存し直すと反映されます (次回起動から有効)。

## v.6.8.2 の主な変更点

- VM Manager の定義XML生成 (新規作成・編集) に `<pm>` 要素 (suspend-to-mem / suspend-to-disk 有効) を追加し、ゲストに ACPI S3/S4 が提示されるようにしました。これが無いとゲストがサスペンドしても QEMU が suspended 状態にならず、「スタンバイ復帰」 (dompmwakeup) で起こせませんでした。既存VMは設定を保存し直すと反映されます (次回起動から有効)。
- 「スタンバイ復帰」でウェイクアップイベントが送れない場合 (s2idle/フリーズで寝ている等) は、キー送信 (左Shift) でも復帰を試みるフォールバックを追加しました。

## v.6.8.1 の主な変更点

- VM Manager の詳細画面に「スタンバイ」と「スタンバイ復帰」ボタンを追加しました。ゲストOSを ACPI S3 スタンバイに入れる (libvirt `dompmsuspend`) と、スタンバイ中のゲストへウェイクアップイベントを送って復帰させる (libvirt `dompmwakeup`) ことができます。従来の「一時停止／再開」はホスト側の pause で、ゲストが自分でスタンバイに入った場合の復帰には使えませんでした。

## v.6.8.0 の主な変更点

- VM Manager の新規作成画面で、「USBタブレット」の次に「SPICE Agent (VNCクリップボード含む)」のチェックボックス (デフォルトOn) と「キーマップ」のプルダウン (デフォルトは日本語 ja、英語 en-us も選択可) を追加しました。作成時に SPICE Agent チャンネルと VNC キーマップがそのまま VM 定義へ反映されます。

## v.6.7.5 の主な変更点

- 「アプリ/設定」の「アプリのインストール」に spice-vdagent 項目を追加しました。VMゲストとして動かす場合に、ホスト側 VMManager の VNC/SPICE コンソールとのクリップボード同期・解像度追従が有効になります。

## v.6.7.4 の主な変更点

- VM Manager の VNC コンソールでクリップボードのコピペが効かない問題に対応しました。VNC のみの VM では SPICE Agent チャンネルを `spicevmc` ではなく QEMU 自身が vdagent プロトコルを処理する `qemu-vdagent` チャネル (clipboard 有効) で生成するようにし、コンソール画面ではゲストでコピーしたテキストをホストのクリップボードへ入れ、「クリップボード」ボタンでホストのクリップボードをゲストへ送れるようにしました (読めない環境では従来の手入力に落とします)。ゲスト側で `spice-vdagent` が動いていることと、VM 設定で SPICE Agent チャンネルが有効なことが前提です。既存 VM は設定を保存し直して再起動すると反映されます。

## v.6.7.3 の主な変更点

- 分割ウィンドウ (`static/novnc-screen.html` / `static/selfrdp-screen.html`) の中央の区切り線がスムーズに動かせない問題を修正しました。ドラッグ中に左右の iframe がマウスイベントを奪って `mousemove` が途切れていたため、pointer capture で区切り線にイベントを固定し、ドラッグ中は iframe の `pointer-events` を止めるようにしました。あわせて区切り線に `touch-action:none` を付け、タッチでもドラッグできるようにしました。また「両方再読み込み」ボタンの左に「切断」ボタンを追加し、右ペインだけ切断/再接続できるようにしました (noVNC 側は切断中の自動再接続も止めます)。

## v.6.7.2 の主な変更点

- VM Manager を v2.8.1 に上げ、ゲストOSが Debian の場合にSSHターミナルが接続できない問題を修正しました。原因は、DHCPクライアントの切替等で同一MACに対するDHCPリース (client-id の異なるもの) が期限切れ前に2つ残り、実際にゲストが使っているIPでない古いリースのIPをSSH接続先に選んでいたことです (一覧・詳細のIP表示ともずれて見えます)。IP解決を表示・SSH・serv-UI連携で共用する `_vm_interfaces` に統一し、同一MACに複数IPがある場合はゲストエージェント報告・ホストのARP実績・最新リースの順で裏付けが取れるIPだけに絞るようにしました。

## v.6.7.1 の主な変更点

- Ventoy-UI を v0.7.1 に上げ、再起動後の特殊化段階で「コンピューターが予期せず再起動されたか、予期しないエラーが発生しました」と表示されてインストールが続行できなくなる問題を修正しました。原因は v0.7.0 で追加した specialize の `oobe.xml` 配置用PowerShell命令 (コマンドライン中の山括弧を含む) や `RunSynchronous` 内のコメントで、26H2の新しいセットアップが特殊化コマンドの失敗・余分なノードを許容せず異常終了していました。これらを撤去し、`DeviceRegion=122` (日本)・`BypassNRO=1` の設定コマンドは `cmd.exe /c ... || exit 0` で包んで失敗してもインストールが止まらない形にしました。

## v.6.7.0 の主な変更点

- Ventoy-UI を v0.7.0 に上げ、Windows 11 26H2 (26300) のOOBEで「国または地域」「キーボードレイアウト」「2つ目のキーボードレイアウトを追加しますか？」で止まる問題を修正しました。v0.6.0 で追加した specialize 側の `Microsoft-Windows-International-Core` は地域設定画面を表示させる原因になるため外し、ロケール4項目はoobeSystemでのみ指定するようにしました。あわせてspecializeのRunSynchronousでデバイスセットアップ地域 `DeviceRegion=122` (日本)・`BypassNRO=1` と `C:\Windows\System32\oobe\info\oobe.xml` 既定値 (言語1041/地域122/キーボード0411:00000411) をOOBE開始前に先行設定し、`ventoy.json` には `VTOY_WIN11_BYPASS_NRO` とテンプレート自動選択 `autosel: 1` を追加しました。
- VM Manager (v2.8.0) の新規VM作成時の既定マシンタイプを QEMU 11.2 (`pc-q35-11.2`) に変更しました。作成フォームでは候補に `pc-q35-11.2` がある場合にそれが初期選択され、XML生成時のフォールバック既定値も `pc-q35-11.2` に統一しました (ホストのQEMUが11.2未満の場合は従来どおり最新のQ35が初期選択されます)。

## v.6.6.0 の主な変更点

- Ventoy-UI を v0.6.0 に上げ、同梱スクリプトが生成する Windows 11 用 `autounattend.xml` を修正しました。`specialize` と `oobeSystem` の両方に `Microsoft-Windows-International-Core` (日本語キーボード `0411:00000411`、`ja-JP`) を追加したことで、OOBE の「国・キーボード・第2キーボードを追加しますか?」画面がスキップされるようになり、インストール先を選んだ後はデスクトップまで自動で進みます。あわせてタイムゾーン (Tokyo Standard Time) の明示と `HideOEMRegistrationScreen` の追加も行いました。
- VM Manager で既存イメージ (Ventoy の qcow2 等) をアタッチして起動すると「Cannot access storage file ... 許可がありません」で失敗する問題を修正しました。既存ファイルのアタッチ時とVM起動時に、書き込み可能なfileディスクの所有権をqemuユーザ用に直すようにし (従来は新規作成・アップロード時のみ実施)、あわせて親ディレクトリに通過権限 (`o+x`) を補うようにしました。これによりホーム配下のイメージでもそのまま起動できます。

## v.6.5.5 の主な変更点

- AIブラウザ操作用の仮想デスクトップ環境のインストールが、PC にログインしていない (ヘッドレス) 環境で「Failed to connect to user scope bus via local transport: そのようなファイルやディレクトリはありません」で失敗する問題を修正しました。`loginctl enable-linger` は次回起動時にユーザーマネージャーを起動するもので実行直後には `/run/user/<uid>/bus` が現れないため、ユーザーサービスを操作する前に system scope で `user@<uid>.service` を起動しバスの出現を待つようにしました。これにより、ログインしなくてもインストールから起動まで完了します (ログイン済みの環境では従来どおりそのまま実行されます)。

## v.6.5.4 の主な変更点

- DeepAI Code の「開く」が、起動に成功しているのに「起動に失敗しました: Command timed out」と誤報する場合がある問題を修正しました。AppImage 起動時はラッパーがパイプを掴み続けて起動コマンド側がタイムアウトしても本体は正常に立ち上がるため、成否をコマンドの終了コードではなくプロセスの有無で判定するようにしました。あわせて、仮想画面 (`:99`) で起動した場合は成功メッセージの確認先を「画面を開く」(noVNC) と案内するようにしました。

## v.6.5.3 の主な変更点

- v6.5.0 のページ移動に伴い残っていた旧案内文を修正しました。「リモート操作」タブの VNC カードの説明と DeepAI Code のインストール完了メッセージが「アプリ/設定」タブを指していたものを「AIブラウザ」タブに直しています。

## v.6.5.2 の主な変更点

- 「AIブラウザ用仮想画面」(noVNC) と「noVNC同時表示」画面の上部バーに「半角/全角」ボタンを追加しました。押すと半角/全角キー (Zenkaku_Hankaku) のキー入力を noVNC 経由で送信し、fcitx5/mozc の IME オン/オフを切り替えられます。手元のキーボードに半角/全角キーが無い場合やモバイル表示でも、クリックで切り替えが可能です。

## v.6.5.1 の主な変更点

- 「AIブラウザ」ページのデスクトップ環境カードに「無効化」ボタンを追加しました。「停止」がその場で止めるだけ（次回起動時に自動再開）なのに対し、「無効化」は自動起動（enable）の解除と停止をまとめて行います。linger 自体は維持します。再び自動起動させるには「開始」を押します（「開始」は自動起動の有効化も兼ねます）。

## v.6.5.0 の主な変更点

- 左サイドバーの「アプリ/設定」の下に「AIブラウザ」項目を追加し、専用ページに OpenCode Desktop カード、DeepAI Code カード、「デスクトップ環境」カードを移動しました。AI エージェントの導入・起動と仮想デスクトップ (AIブラウザ用 Chromium) の操作をアプリ/設定から切り離して一か所にまとめています (各カードの機能自体は従来どおりです)。

## v.6.4.0 の主な変更点

- 「アプリ/設定」の「セキュリティ」カードの下に「デスクトップ環境」カードを追加しました。デスクトップ環境のない (CUI) PC でも、フルデスクトップを入れずに AI エージェントが操作する headed Chromium と人間用 noVNC 画面を動かせる最小構成 (Xvfb `:99` 1280x800 + openbox + Chromium + x11vnc + fcitx5-mozc + noto-fonts-cjk) を導入・起動・停止・再起動できます。Chromium はプロファイル (`~/.config/chromium-ai`) を永続化し CDP を `127.0.0.1:9222` で公開するため、Playwright 等が既存ブラウザへ接続でき、人間が noVNC で手動ログインしたセッション (Cookie・二段階認証・CAPTCHA 対応) を AI 側もそのまま引き継げます。x11vnc は `127.0.0.1:5999` のみ待受・パスワード認証とし、noVNC の配信と WebSocket 中継は実画面用 noVNC と同じく cachy-UI が同一オリジン (`/ai-novnc`) で行うため、新しい公開ポートは増えず SSH 転送も不要です (VM Manager の websockify とポート競合もしません)。起動は同梱ランチャー (`scripts/ai-browser-env.sh`、手動で start/stop/status/restart も可能) を呼ぶユーザーサービス (`cachyui-ai-browser.service`) で行い、インストール時に linger を有効化するため PC 起動時から自動起動します。VNC パスワードは実画面用とは別の (`~/.config/cachyui-ai-browser/`、0600) 自動生成で、カードから再生成できます。運用メモは `~/AI_BROWSER_README.md` にも配置されます。
- OpenCode Desktop の「Pairing linkを表示」がいつまでも「ペアリングリンクを発行しています...」のままになる場合がある問題を修正しました。既定ポート 49374 を別ユーザーの opencode プロセス（例: root で動く別の OpenCode）が占有していると、インストール時の「ポート使用中なら既存サービスを利用する」判定がそれを自分のサービスと誤認し、ユーザーのサービスが起動されないまま、ペア発行も相手違いで失敗していました（実際には約20秒粘ってからスタックトレースで失敗）。対策として、(1) インストール時に待受プロセスの所有者を確認し、別ユーザーならユーザーのサービスを別ポート（49376）で起動して Tailscale Serve の転送先も合わせる、(2) バックエンドは実ポートを `service.json` から解決し、「開く」/ペア発行/再起動の際に未起動なら自動で起動（占有時は別ポートを `service set port` で設定して起動）して Serve 転送先を実ポートへ寄せる、(3) ペア発行は未導入時もバイナリがあれば起動から試み、失敗時はスタックトレースではなく要点だけを表示する、ようにしました。

## v.6.2.0 の主な変更点

- ダッシュボードの「メモリ使用量」で、%表示とGB表示が食い違う問題を修正しました。固定している psutil 6.1.1 では `used` が `total - free - cached - buffers` で計算される一方、`percent` は `(total - available) / total` で計算されており、memfd 共有メモリのゲストRAM (`Shmem`) が `Cached` に含まれてしまうため、GB表示からVM分が抜けていました (例: 39.2% なのに 1.3 GB / 15.0 GB)。API側で `used` を `percent` と同じ `total - available` で統一し、%とGBが一致するようにしました。
- あわせて、メモリ使用量の内訳としてVM側の使用量をカッコで表示するようにしました (例: `5.9 GB (VM 4.5 GB) / 15.0 GB`)。VM使用量は稼働中の `qemu-system*` プロセスのRSS合計 (libvirt の `dommemstat` の `rss` とほぼ同じ値) で、複数のVMがあれば合算します。割り当て量ではなく実際に常駐している量の目安であり、合計使用量の内数として表示します。VMが起動していない場合はカッコ部分を省略します。

## v.6.1.3 の主な変更点

- 「リモート操作」の「VNCで接続」で、一度画面共有を許可しても PC 再起動後に許可ダイアログが再び表示される問題を修正しました (「noVNC同時表示」と共用するセットアップ処理のため、両方に効きます)。v.6.1.2 で PermissionStore へ接続するユーザーは直しましたが、複製用の `gdbus call` に型シグネチャ `(sbsass)` / `(sbsv)` を引数として渡していたため、それ自体が第1パラメーターとして解釈されて型不一致で常に失敗し、UUID 形式の別名キーが作られていませんでした。シグネチャを渡さず各パラメーターを個別に渡す形に直し、あわせて `SetValue` の variant 値の形式 (`<(... )>` の外枠と `[byte ...]` の配列表記) を修正しました。失敗時はトークンを伏せたうえで理由をログに出力します。また、稼働中の VNC サーバーがある状態で token を変換した場合はサーバーを再起動して新しい token を読み直すようにしました (再起動しないと起動中の w0vncserver が旧形式の token を持ち続けます)。これにより、初回に許可すれば次回以降は PC 再起動後もダイアログなしで「VNCで接続」/「noVNC同時表示」のどちらからでも接続できます。

## v.6.1.2 の主な変更点

- 「VNCで接続」で、画面共有の許可を一度承認しても PC 再起動後に毎回ダイアログが出る場合がある問題を修正しました。restore token の形式不一致 (TigerVNC は UUID 形式のみ読めるが portal は base64url を返す) への対策として、起動時に token を UUID 形式へ変換して PermissionStore へ別名キーとして複製する処理は「noVNC同時表示」と共用していましたが、その複製が root で動作する cachy-UI プロセスのまま `gdbus --session` を実行していたため、ログインユーザーのセッションバスに接続できず静かに失敗していました (トークンが既に UUID 形式の環境では気付きにくい問題でした)。複製をプライマリユーザーとして実行し (DBUS_SESSION_BUS_ADDRESS / XDG_RUNTIME_DIR / HOME をそのユーザーのセッションに合わせる)、失敗時はログに理由を出すようにしました。これにより、「noVNC同時表示」を実行したことのない環境でも、初回に画面共有を許可すれば次回以降 (PC 再起動後も) ダイアログなしで接続できます。

## v.6.1.1 の主な変更点

- 「リモート操作」タブの「VNCで接続」カードに表示サイズ切替ボタン「小 / 中 / 大」を追加しました。「小」が従来のサイズ (コンテンツ列幅いっぱい・高さ最大720px) で、「中」と「大」は表示領域がコンテンツ列の最大幅 (1200px) をはみ出してウィンドウ幅に近い大きさ (中: 最大1560px・高さ最大1000px、大: ウィンドウ幅いっぱい・高さ最大94dvh) になります。選択はブラウザ内に保持されます。サイズ変更時と全画面切替時には noVNC (iframe) へリサイズを明示的に通知し、自動スケーリングを再計算させるようにしました (従来は全画面にしても表示サイズが大きくならない場合がありました)。

## v.6.1.0 の主な変更点

- 「リモート操作」タブの「接続先: この PC」カードの上に「VNCで接続」カードを追加しました。「アプリ/設定」の「noVNC同時表示」と同じ TigerVNC サーバー (Wayland: `w0vncserver` / X11: `x0vncserver`、`cachyui-novnc` ユーザーサービス、127.0.0.1:5910 のみ待受) を共用し、noVNC を同タブ内に埋め込んでこのPCの実画面を操作できます。VNC パスワードは自動生成されてサーバー側 (`~/.config/cachyui-novnc/`、0600) に保存され、フラグメント経由で noVNC に自動入力されるため毎回の認証入力は不要です (スケーリング既定は「ローカルでスケーリング」、承認ダイアログ待ちの間は無制限に自動再接続)。そのため CachyOS のリモートデスクトップ設定 (krdp) や SelfRDP の導入なしに手軽に使えます (SelfRDP 未導入時も VNC カードが表示されます)。Wayland では初回のみ、このPCの画面に画面共有の許可ダイアログが表示されることがあるため実機で許可してください (一度許可すれば記憶され、次回以降は自動接続)。バックエンドは準備処理 (`/api/remotedesktop/novnc-setup`) とパスワード取得 (`/api/remotedesktop/novnc-password`) のエンドポイントを追加し、OpenCode 側 (`/api/opencode-desktop/novnc-*`) と共通処理を共用します。状態は `/api/remotedesktop/novnc/status` で返し、カードのバッジに表示します。新しい公開ポートは増やしません (noVNC 資産配信と WebSocket 中継は cachy-UI 3355 が同一オリジンで行います)。

## v.6.0.3 の主な変更点

- Cachy-Update 後に Easy LXD が起動しなくなる別の問題を再発防止しました。sqlite の更新で LXD (dqlite) が起動時にクラッシュすると、`lxd.service` の start-post (waitready) が長時間詰まり、その完了待ち (After) で easy-lxd の起動までブロックされていました。対策は次のとおりです。(1) easy-lxd ユニットの `After` から `lxd.service` を外し (Arch 系は `lxd.socket` のみ)、EasyLXD UI が LXD デーモンの状態に依存せず起動するようにしました。(2) 互換ガードを LXD 対応に拡張しました。sqlite / lxd / dqlite のトランザクション後のフックと起動時チェックサービス (`cachyui-guard-lxd.service`) で `--lxd-check` を実行し、LXD を再起動して新しいライブラリで起動できるか確認します。クラッシュする場合は LXD データベースを `/root/lxd-database-backup-*` へバックアップしたうえで、キャッシュ内の旧 sqlite へ戻して起動し直します。(3) selfcode / easy-lxd が有効なのに起動していない場合はガードの最後に起動します。いずれも正常時は LXD の再起動確認のみで、バージョン固定や IgnorePkg の恒常設定は行いません。

## v.6.0.2 の主な変更点

- Cachy-Update 後に Easy LXD / selfcode が起動しなくなる問題を再発防止しました。原因は `cachyupdate` で simdjson の SONAME が変わると、旧 SONAME にリンクされたシステム版 `node` が起動できなくなるのに、pacman の依存はパッケージ名単位のため不整合が自動検出されないことでした。対策は3層です。(1) ALPM フック (`scripts/99-cachyui-simdjson-guard.hook` + `scripts/simdjson-node-guard.sh`、setup.sh が `/etc/pacman.d/hooks/` と `/usr/local/lib/cachyui/` へ導入): simdjson / nodejs の全トランザクション後に不足ライブラリを確認し、壊れている場合のみ node が必要とする SONAME を含むキャッシュ済み simdjson へ `pacman -U` で合わせ直して selfcode / easy-lxd を再起動します。UIを経由しない更新 (デスクトップ版 Cachy-Update・端末の pacman) でも効きます。(2) UI経由の各更新API (一括更新・強制更新・Cachy-Update一括更新の公式直後と最終確認・simdjson/nodejs単体更新) の直後にも同じ条件付き復旧を行い、ターミナル版 Cachy-Update の末尾でもガードを実行します。(3) 従来の手動ダウングレードボタンは「node が壊れている場合のみ必要 SONAME の版へ合わせ直す」条件付きに変更しました。正常な node を無条件に旧版へ戻すと逆に壊れることがあったためです。いずれも node が正常なときは何もせず、IgnorePkg の恒常設定も行いません。

## v.6.0.1 の主な変更点

- 「noVNC同時表示」で、PC 起動後に画面共有の許可ダイアログが表示されてから承認するまで（または承認せず放置している間）分割ページの右ペイン (noVNC) が自動で再接続を試み続けるようにしました。KWin/portal は再起動後に画面共有の restore token を忘れるようで、TigerVNC の `RememberDisplayChoice=Always` でも毎回ダイアログが出ます（VNC 側の不具合）。そこで noVNC の自動再接続を有効にし (`reconnect=true&reconnect_delay=1000&reconnect_max_attempts=0`)、実機または SelfRDP の画面に表示される許可ダイアログで「許可」を押せば、ブラウザ側を触らずに 1〜2 秒でそのまま繋がるようにしました。あわせて、分割ページを開いたまま PC を再起動・スリープ復帰したときは、noVNC からの切断通知 (`postMessage`) を受けて数秒後に右ペインを自動で再読み込みします。noVNC 本体 (`vmmanager/novnc/app/ui.js`) には再接続の最大試行回数 (`reconnect_max_attempts`、0 は無制限) の設定、再接続時の最新パスワードの再取得、切断途中の状態からの再接続、手動キャンセル時の再接続抑止を追加しました。 - あわせて、PC 再起動後の初回に毎回画面共有の許可ダイアログが出る問題を修正しました。原因は TigerVNC 1.16.2 の `w0vncserver` が restore token を UUID 形式でしか読めない一方、xdg-desktop-portal 1.22 が 22 文字の base64url token を返すことです。noVNC 起動時に、portal の PermissionStore (`remote-desktop` テーブル) へ UUID 形式の別名キー (同じ restore_data) を複製し、`~/.local/state/tigervnc/restoretoken` を UUID 形式へ揃えるようにしました。これにより 2 回目以降は保存済みの許可が restore され、ダイアログなしで接続できます。
- 「noVNC同時表示」接続時のスケーリングモードの既定を「ローカルでスケーリング」(`resize=scale`) に変更しました。従来の既定「リモートリサイズ」では右ペインの大きさに合わせてこのPC側の画面解像度自体が変わってしまうため、実画面を共有する場合はブラウザ側で拡大縮小するローカルスケーリングの方が安全です。noVNCの設定パネルから従来どおり変更もできます。

## v.6.0.0 の主な変更点

- 「アプリ/設定」の OpenCode Desktop カードに「SelfRDP同時表示」の左隣へ「noVNC同時表示」ボタンを追加しました。Wayland セッションでも noVNC による同時表示ができます (旧 x11vnc 方式は XWayland rootless の画面を取得できないため廃止されていましたが、今度は Wayland 対応の TigerVNC `w0vncserver` を使います。KDE/KWin では xdg-desktop-portal の ScreenCast/RemoteDesktop + PipeWire 経由で実画面を取得し、wlroots 系コンポジタではそのプロトコルを直接使います。`wayvnc` は wlroots 専用で KWin では使えないため採用していません。X11 セッションでは同パッケージの `x0vncserver` を使います)。「noVNC同時表示」を押すと、バックエンドが tigervnc の導入 (初回のみ)、VNC パスワードの自動生成 (`~/.config/cachyui-novnc/` に 0600 で保存)、プライマリユーザーのデスクトップセッションでのユーザーサービス (`cachyui-novnc`、127.0.0.1:5910 のみ待受) 起動を冪等に行い、分割ページ (`static/novnc-screen.html`、左 OpenCode + 右 noVNC) を別タブで開きます。noVNC 資産の配信と WebSocket 中継は cachy-UI (3355) が同一オリジンで行うため、新しい公開ポートは増やしません (websockify プロセスや Tailscale Serve の追加も不要です)。初回接続時はこのPCの画面に Portal の画面共有許可ダイアログが表示されるため、実機または SelfRDP で許可してください (`-RememberDisplayChoice Always` で restore token が保存され、次回以降はダイアログなしで自動接続されます)。

## v.5.9.0 の主な変更点

- 「アプリ/設定」の「OpenCode Desktop」カードに「最小化で起動する」チェックボックスを追加しました。チェックすると、ログイン時の自動起動などで起動した OpenCode Desktop のウィンドウが前面に出ず、最小化状態で立ち上がるようになります (KWin のウィンドウルール (`~/.config/kwinrulesrc`) で OpenCode のウィンドウを起動時に最小化する設定を追加し、KWin に再設定を通知します。初回表示時のみ最小化されるため、タスクバーから通常どおり復元できます)。チェック状態はカードを開いたときに読み込んで表示します。

## v.5.8.0 の主な変更点

- 「初期設定」カードの「デスクトップアニメーションを一括無効化する」の下に「自動ログイン」項目を追加しました (スクリーンロックを無効化する項目の上)。「有効」を押すと、KDEシステム設定 > ログイン画面 の自動ログインを有効にするため、現在のユーザーで自動ログインするよう設定します (`/etc/plasmalogin.conf` の `[Autologin] User` を現在のユーザーに、`Session` を有効なセッションに設定します。SDDM 環境では `/etc/sddm.conf`。次回の起動時から反映されます)。現在の設定はバッジと詳細で確認できます。

## v.5.7.2 の主な変更点

- 「初期設定」の「デスクトップアニメーションを一括無効化する」の状態表示の反転を修正しました。一括無効化を適用済み (すべてのプルダウンが「なし」で、チェックボックスもすべてOff) の場合に「無効」と表示されていましたが、他の初期設定項目と揃え、「有効」と表示するようにしました (API に `enabled` を追加し、フロント側は `all_disabled` へのフォールバックも持たせています)。

## v.5.7.1 の主な変更点

- 「初期設定」の「スクリーンロックを無効化する」の修正です。`Autolock=false` だけを書いていたため、KDEシステム設定 > スクリーンロック の「画面を自動的にロックする」が「しない」にならず既定の「5 分」のまま表示されていました (KCM は表示を `Timeout` だけで決めるため)。KCM で「しない」を選んだ時と同じく `Timeout=0` も書くようにし、`org.kde.screensaver` の `configure` でスクリーンロックに設定を再読み込みさせます。あわせて、書き込み後に「しない」になっていない場合は失敗として返し、`Autolock=false` のみで `Timeout` が残っている状態はバッジを「無効」と表示して再適用を促すようにしました。

## v.5.7.0 の主な変更点

- 「初期設定」カードに「Profile-sync-daemonとBpftuneを有効化」項目を追加しました (デスクトップセッションを空のセッションで開始する項目の下)。「有効」を押すと、CachyOS Hello の「チューニング」の「Profile-sync-daemon を有効化」と「Bpftune を有効化」のチェックを入れた状態にします (パッケージが未導入の場合は `profile-sync-daemon` と `bpftune-git` をインストールし、`psd.service` (ユーザー) と `bpftune.service` (システム) を有効化して開始します)。現在の状態はバッジと詳細で確認できます。

## v.5.6.0 の主な変更点

- 「初期設定」カードに「デスクトップセッションを空のセッションで開始」項目を追加しました (省電力機能を無効化する項目の下)。「有効」を押すと、KDEシステム設定 > デスクトップセッション の「確認を求める」のチェックを外し、「ログイン時」を「空のセッションで開始」に設定します (`~/.config/ksmserverrc` の `[General] confirmLogout=false` と `loginMode=emptySession` を書き換え)。ログイン時の動作は次回のログインから反映されます。現在の設定はバッジと詳細で確認できます。

## v.5.5.0 の主な変更点

- 「初期設定」カードに「省電力機能を無効化する」項目を追加しました (スクリーンロックを無効化する項目の下)。「有効」を押すと、KDEシステム設定 > 電源管理 の「非アクティブ時」を「何もしない」、「自動的に暗くする」と「スクリーンの電源を切る」を「しない」に設定します (すべてのプロファイル: AC/バッテリー/低バッテリー、`~/.config/powerdevilrc` を書き換え、powerdevil デーモンを再起動して反映)。現在の設定はバッジと詳細で確認できます。

## v.5.4.0 の主な変更点

- 「初期設定」カードの「デスクトップアニメーションを一括無効化する」の下に「スクリーンロックを無効化する」項目を追加しました。「有効」を押すと、KDEシステム設定 > スクリーンロック の「画面を自動的にロックする」を「しない」に設定します (`~/.config/kscreenlockerrc` の `[Daemon] Autolock` を `false` に書き換え、KWin に再設定を通知)。現在の設定はバッジと詳細で確認できます。

## v.5.3.0 の主な変更点

- 「初期設定」カードに「壁紙をBingにする」項目を追加しました (デスクトップアニメーションを一括無効化する項目の上)。「有効」を押すと、KDEシステム設定 > 壁紙 の「壁紙のタイプ」を「今日の写真」、`プロバイダ` を「Bing」に設定します (plasmashell のスクリプトAPI経由で全デスクトップに適用し、届かない環境では `plasma-org.kde.plasma.desktop-appletsrc` を直接書き換えます)。現在の設定はバッジと詳細で確認できます。

## v.5.2.0 の主な変更点

- OpenCode Desktop の生存チェックを追加しました (antiX-UI からの移植)。`opencode serve --service` は cachy-UI 経由で起動されるため `cachyui.service` の cgroup に属し、cachy-UI を再起動すると一緒に終了していました (`KillMode=control-group`)。起動時のウォッチドッグが定期的に `127.0.0.1:49374` の HTTP 応答を確認し、応答しない場合は自動で再起動します (固まった既存プロセスがポートを握っている場合は終了させてから再起動)。あわせて「開く」/ペア発行時にも同じ健全化を行うため、「再起動」ボタンを押さなくても接続できるようになりました。

## v.5.0.1 の主な変更点

- 「アプリ/設定」の OpenCode Desktop をインストールして「開く」を押すと「Tailscale Serve の 3379 番が設定されていません」と表示される問題を修正しました。ターミナルへ複数行を一括投入していたため、fish 環境では実行中の `opencode service status` が後続行の `tailscale serve` 設定を標準入力として消費し、設定行がシェルに届いていませんでした (実機で再現)。インストールコマンドを1行にまとめ (serve 設定は `;` で接続し成否に縛られない)、`service start` / `service status` の標準入力を `/dev/null` にしました。あわせて「開く」時に Serve が未設定なら、バックエンドから設定し直してから URL を返すようにし、再インストールなしで開けるようにしました。

## v.5.0.0 の主な変更点

- 「アプリ/設定」に「DeepAI Code」カードを追加しました (OpenCode Desktop カードと同様の配置)。DeepAI Code は Web UI / serve モードを持たないデスクトップアプリのため、「インストール」はターミナルで paru 導入 + AUR `deepai-code-bin` (公式 AppImage を展開するプロプライエタリパッケージ) 導入を行い、「開く」はバックエンドがプライマリユーザーのデスクトップセッション (DISPLAY / WAYLAND_DISPLAY 等を `/proc` から検出) を引き継いでこのPCの画面で起動します。画面は実機、または「リモート操作」タブの SelfRDP で確認できます。Tailscale Serve での公開は行いません。ログイン中のデスクトップセッションがない場合や未導入の場合は、カード内に理由を表示します。

## v.4.9.3 の主な変更点

- 「アプリ/設定」の OpenCode Desktop カードの「VNC同時表示」を「SelfRDP同時表示」に置き換えました。x11vnc/noVNC 方式 (systemd サービス2本・Tailscale Serve 6081・専用 venv) は廃止し、分割ページ (`static/selfrdp-screen.html`) の右ペインに既存の SelfRDP (KRDP/RDP) の「リモート操作」タブを埋め込み表示する方式にしました。これにより Wayland セッションでも同時表示が利用できます (x11vnc は XWayland (rootless) の画面を取得できないため方式を変更)。SelfRDP が未導入・未稼働の場合は、分割ページを開かず「先に『リモート操作』タブでSelfRDPを導入してください」と案内してタブへの移動ボタンを表示します。新しい公開ポートは増やしません (分割ページも cachy-UI と同じ 3355 番で配信します)。

## v.4.9.2 の主な変更点

- 「VNC同時表示」の x11vnc で、認証ファイル (MIT-MAGIC-COOKIE) の場所を起動時に自動検出するようにしました。従来は `~/.Xauthority` 固定だったため、そのファイルが無い環境 (KDE Wayland の XWayland では `/run/user/<uid>/xauth_*` に配置) では x11vnc が起動できず、noVNC 側で「サーバへの接続に失敗しました」になっていました。なお Wayland セッションでは XWayland (rootless) の制限により x11vnc で実画面を取得できないため、実画面の配信には X11 セッションが必要です。

## v.4.9.1 の主な変更点

- 「VNC同時表示」のセットアップで websockify の専用 venv ( `~/workspace/cachyui-vnc/venv` ) をプライマリユーザーで作成できない問題を修正しました。`~/workspace` が root 所有の環境ではユーザー側で親ディレクトリを作成できないため、親ディレクトリを root で作成して所有者をユーザーに切り替えてから venv・pip 導入を行うようにし、失敗時は原因の詳細を表示するようにしました。

## v.4.9.0 の主な変更点

- 「アプリ/設定」の OpenCode Desktop カードに「VNC同時表示」を追加しました (antix-UI からの移植)。Web 版 OpenCode では GUI プラグインが実行されないため、この PC の実画面を x11vnc (127.0.0.1:5910) と websockify/noVNC (127.0.0.1:6081) で配信し、OpenCode (左) + 画面 (右) の分割ページ (同梱 `static/vnc-screen.html` を `/usr/share/novnc/screen.html` へ配置) を別タブで開けるようにしました。初回はパッケージ導入 (pacman の `x11vnc`、websockify は専用 venv への pip 導入)、systemd サービス2本 (`cachyui-x11vnc` / `cachyui-novnc`) の登録、Tailscale Serve の HTTPS:6081 公開 (テールネット内のみ) を冪等なセットアップ API で行います。VM Manager の websockify (6080) と競合しないよう 6081 にし、noVNC は同梱の `vmmanager/novnc` を `/usr/share/novnc` へ配置します。実画面の配信には X11 セッション (`:0`) が前提です (Wayland セッションでは配信できません)。

## v.4.8.0 の主な変更点

- Easy LXD (v3.1.0) のアプリ一覧から selfEx のカードを削除しました（`APP_REGISTRY` からエントリを削除し、README のアプリ一覧表からも除去。コンテナ内にインストール済みの selfEx 本体や登録情報には触れません）。

## v.4.7.0 の主な変更点

- VM Manager (v.2.7.0) で、稼働中の VM でもスナップショットを作成できるようにしました。稼働中は VM を止めずにディスクのみの外部スナップショット（メモリ状態は含まない）を作成し、停止中は従来どおり内部スナップショットを作成します。UEFI（raw 形式 NVRAM）や virtio-vga-gl を使う VM では従来方式（内部・メモリ込み）が稼働中に作成できないため、この方式にしています。作成画面で「ゲストエージェントでファイルシステムを凍結する」を選ぶと、qemu-guest-agent 導入時のみ FS 凍結付きで採取し、失敗時は凍結なしに自動フォールバックします。

## v.4.6.1 の主な変更点

- VM Manager の埋め込み表示で「一覧 / SSHターミナル」(トップページへのリンク) を押すと、cachy-UI のトップページが入れ子に表示される問題を修正しました。VM Manager のトップページ (`/`) へのリンク・遷移・リダイレクトを `/vmmanager/` 配下に書き換えるようにしています。

## v.4.6.0 の主な変更点

- VM Manager (v.2.6.0) の PCI パススルー欄に「SR-IOV（Intel iGPU）」カードを追加しました。SR-IOV 対応ドライバ（i915-sriov-dkms）の導入、systemd 登録による VF 数の永続化、作成した VF の VM への割当て・解除を行えます。
- VM Manager のグラフィックス設定に「モニタ解像度」項目を追加しました。virtio 系ビデオの起動時初期解像度をプリセットまたは任意の幅×高さで指定できます。

## v.4.5.0 の主な変更点

- VM Manager (v.2.5.0) のグラフィック（ビデオモデル）プルダウンに「VirtIO Native Context」を追加しました。選択時は QEMU の DRM native context（`virtio-vga-gl` + `blob` / `hostmem` + `drm_native_context=on`）が有効化され、メモリ共有（memfd）と `egl-headless` 表示が自動で付与されます。VNC / SPICE(2D) は併用でき、ゲスト Linux カーネル 6.14 以降 / 対応 Mesa と、ホスト側 QEMU / virglrenderer の対応が前提です。

## v.4.4.4 の主な変更点

- OpenCode Desktop のインストール時に `opencode service stop` を実行していたため、cachy-UI 自身のサービスまで停止して Tailscale Serve の設定（3379 番）まで到達しない問題を修正しました。49374 が既に待ち受けている場合はそのサービスを利用し、サービスを停止しないようにしました。

## v.4.4.3 の主な変更点

- 「アプリ/設定」の OpenCode Desktop で、「開く」を押すと「このサーバーにアクセスできません」になる問題を修正しました。インストール時のサービス起動ユーザーをバックエンドのプライマリユーザー解決に合わせ、root で動いている古いサービスを停止してから必ずログインユーザーで起動し直します。Tailscale Serve の 3379 番が未設定の場合は、原因が分かるメッセージを表示します。

## v.4.4.2 の主な変更点

- 「アプリ/設定」の OpenCode Desktop インストールでターミナルに送信するコマンドを修正しました。opencode の実行ファイルを解決する処理を `sh -c` 内に閉じ込み、fish などのシェルに貼り付けても `=` の使用エラーで止まらないようにしました。

## v.4.4.1 の主な変更点

- 「ディスク」-「ディスク情報」のマウント表示で、btrfs のように 1 つのパーティションが複数マウントされている場合にルート (`/`) を優先して表示するようにしました。LXD のストレージプール等がマウント先として表示される問題を修正しています（Disk Manager 側も同様）。

## v.4.4.0 の主な変更点

- 「アプリ/設定」に「スピードテスト」カードを追加しました。Ookla 公式 Speedtest CLI をインストールし、日本のサーバーで下り/上り速度・Ping・ジッタ・パケットロスを計測して結果を表示します。

## v.4.3.1 の主な変更点

- VM Manager のインストール時に、libvirt/QEMU 実行ユーザーへストレージプールまでの親ディレクトリの通過権限 (ACL の `x`) を付与するようにしました。ホームディレクトリが `700` でも VM イメージにアクセスでき、`Cannot access storage file ... Permission denied` を回避できます。

## v4.3.0 の主な変更点

- 同梱アプリ (selfcode / VM Manager / Easy LXD / SelfRDP / Ventoy-UI / Disk Manager) が利用するデータ置き場を、すべて `~/workspace` 配下に統一しました。VM イメージの libvirt プール、LXD 共有データ、selfcode の設定・beacon データ、SelfRDP のプロファイルなどが対象です。
- 既存環境の `/opt` に残っているデータは新置き場へ自動移行し、旧パスは後方互換の検出・移行元としてのみ扱います。

## v4.2.0 の主な変更点

- Ventoy-UI の Windows11 設定スクリプト (`ventoy-win.sh`) をリポジトリ内に同梱しました。GitHub 等からのダウンロードなしで、同梱スクリプトを作業ディレクトリへコピーして実行します。

## v4.1.0 の主な変更点

- 「アプリ/設定」の一番下に「セキュリティ」カードを追加しました。SSH の Tailnet 内限定化・SSH の無効化・KDE Connect の有効/無効を、現在の状態を確認しながら切り替えられます。
- 「公開ポート」の「サービスを検出」が UFW の許可状況も反映するようになりました (待受アドレスだけでなく、LAN から実際に到達できるかを表示します)。

## v4.0.0 の主な変更点

- **公開ポートは v3.x と同じ 3355 に戻しました**。同梱アプリは cachy-UI と同じポート経由で利用します。
- **連携アプリのソースをすべてこのリポジトリに同梱**し、各アプリのリポジトリからの取得を廃止しました（selfcode / Disk Manager / selfEx / VM Manager（noVNC 含む）/ Easy LXD / SelfRDP / Ventoy-UI）。
- selfcode / Disk Manager / selfEx / VM Manager / Easy LXD は **右ペインの専用ページに埋め込み表示**します。HTTP / SSE / WebSocket は cachy-UI の `/<app>/` プロキシ経由で中継するため、**別の公開ポートは不要**です。
- インストール／アップデートは同梱ソースから行い、各アプリ内の上流リポジトリから取得する更新ボタンは隠しました。
- cachy-UI のアップデート (`setup.sh`) 時に、同梱アプリのソースをインストール先へ自動同期します。
- ISO パーティション作成 (`scripts/create-isopart.sh`) と日本語入力 (`scripts/cachyos-mozcjp.sh`) も同梱しました。

## serv-UI からの主な変更点

| 項目 | serv-UI (Ubuntu) | cachy-UI (CachyOS / v.4.4.2) |
|------|------------------|------------------------------|
| パッケージ管理 | apt (`apt update/upgrade`, dpkg修復) | pacman (`pacman -Qu/-Syu/-Syyu`, キーリング修復, 孤立パッケージ削除) + AUR / Flatpak 更新 (cachy-update 相当) |
| ブートローダ編集 | GRUB編集 (`/etc/grub.d/40_custom` + `update-grub` + `grub-reboot`) | Limine編集 (`/boot/limine.conf` の `/+ISO Boot` + `/boot/isos/` カーネル取り出し。即時反映) |
| ISOブート方式 | GRUB loopback (ISO内カーネル直接起動) | cachy-isoboot 方式 (ISOから `vmlinuz` / `initramfs` を取り出して linux プロトコル起動。archiso/casper/live 対応) |
| /iso 作成 | 手動 | 同梱の `create-isopart.sh` をターミナルで実行 (Btrfs縮小 + ext4 /iso 作成) |
| ISOダウンロード | Ubuntu ISO一覧 + 汎用URL | CachyOS ISO一覧 (desktop / kde / handheld / cli のエディション選択) + 汎用URL |
| バックアップ/復元 | GRUBループバック + `grub-reboot` による次回1回起動 | cachyos-clonezilla-auto 方式 (Limine サブエントリ Clonezilla-AutoBackup/Restore + default_entry 操作。toram 必須)。Clonezilla Live ISO のダウンロードにも対応 |
| ディスク管理 | このUI内でパーティション操作 | ディスク情報は表示専用。作成・削除・マウント等操作は同梱の「Disk Manager」に分離 |
| Timeshift | あり (rsync/btrfs) | なし (snapper があるため当面外す) |
| 連携アプリ導入先 | Ubuntu版リポジトリ | このリポジトリに同梱 (外部リポジトリから取得しません) |
| インストール先 | `/opt/servui` / `servui` ユーザー / `servui.service` | `~/workspace/cachyui/cachyui-main` / プライマリユーザー所有 / `cachyui.service` |
| ポート | 3355 | 3355 (同じ)。同梱アプリは cachy-UI と同じポート経由 (3329 / 3339 / 3361 / 3362 / 3363 / 3379 / 8090 は公開しません) |

## 機能

| 機能 | 説明 |
|------|------|
| ダッシュボード | CPU・温度・メモリ・ディスク使用率、トッププロセス、システム情報を表示 |
| サービス管理 | systemdサービスの起動・停止・再起動・有効化/無効化・ステータス確認 |
| パッケージ管理 | pacman更新確認・一括更新 (`-Syu`)・個別更新・DB更新/キーリング修復・強制更新 (`-Syyu`)・孤立パッケージ削除。公式/AUR/Flatpak をまとめて確認・更新する cachy-update 相当の一括更新、AUR・Flatpak の個別更新にも対応 |
| 公開ポート | `ss -tulnp` で待受ポートとプロセスを一覧表示し、LANからの到達性を表示 |
| ターミナル | ブラウザ上のWebターミナル (ユーザーアカウントで~に接続)。サーバー側でセッションを保持するため、ブラウザを閉じても実行中の処理は継続し、再接続時に出力を復元。「新規セッション」「クリア」「セッション終了」ボタンを装備 |
| Wi-Fi管理 | 周囲のWi-Fiスキャン・接続・切断・保存済み接続の削除・Wi-FiラジオのON/OFF |
| ディスク | ディスク・パーティション情報の表示専用ページ。パーティションの作成・削除・マウント・LVM操作は同梱の「Disk Manager」で実施 |
| Limine編集 | Limineエントリー一覧・削除、ISOブートエントリー追加 (cachy-isoboot 方式)、/iso 状態表示・同梱 `create-isopart.sh` の実行、CachyOS ISO (エディション選択)・汎用ISOダウンロード（/isoへwget保存、進捗表示・キャンセル対応）、default_entry・表示時間(timeout) 設定 |
| Easy LXD | 同梱ソースからオンデマンド導入。右ペインの専用ページで操作し、未導入なら「インストール」ボタンでターミナルにコマンドを送信。導入後は `/easylxd/` プロキシ経由で埋め込み表示 (SSE とターミナル WebSocket も同一オリジン中継) |
| VM Manager | 同梱ソース (noVNC 含む) からオンデマンド導入。右ペインの専用ページで操作し、未導入なら「インストール」ボタンでターミナルにコマンドを送信。導入後は `/vmmanager/` プロキシ経由で埋め込み表示 (SSH WebSocket と noVNC の websockify も同一オリジン中継) |
| selfEx | 同梱ソースからオンデマンド導入。右ペインの専用ページで操作し、未導入なら「インストール」ボタンでターミナルにコマンドを送信。導入後は `/selfex/` プロキシ経由で埋め込み表示 (WebSocket ターミナルも同一オリジン中継) |
| Disk Manager | 同梱ソースからオンデマンド導入。右ペインの専用ページの「インストール」ボタンでターミナルにコマンドを送信し、進捗・エラーをその場で確認できる。導入後は `/diskmanager/` プロキシ経由で埋め込み表示 (ログストリームも同一オリジン中継) |
| selfcode | 同梱ソースからオンデマンド導入。右ペインの専用ページの「インストール」ボタンでターミナルにコマンドを送信し、進捗・エラーをその場で確認できる。導入後は `/selfcode/` プロキシ経由で埋め込み表示 |
| リモートデスクトップ | 「接続先: この PC」カードの上に「VNCで接続」カードを置き、TigerVNC (「noVNC同時表示」と共用) + noVNC でこのPCの実画面を操作可能 (krdp/RDP サーバー設定・SelfRDP 導入不要、VNC パスワードは自動生成・保存で毎回の入力不要、表示サイズは「小/中/大」で切替可能)。あわせて同梱の [SelfRDP](https://github.com/hirogura/selfrdp.git) の IronRDP WASM クライアントを内蔵。この PC (127.0.0.1:3389) 専用で、ユーザー名・任意パスワード・解像度を指定して接続。表示は「縮小して全体表示」(既定) / 「ウィンドウに合わせる」 / 「原寸大」から選択。方式は自動判定、描画は軽量化固定。接続中は半角/全角・変換・無変換・Ctrl+Alt+Del・Win・Alt+Tab の特殊キーを送信可能。未導入時はターミナルでインストール (Devolutions Gateway のバイナリのみ公式リリースから取得)。SelfRDP 未導入時も VNC カードは利用可能 |
| バックアップ/復元 | /iso 内の Clonezilla Live ISO からカーネルを取り出して Limine 起動する無人パーティションバックアップ・復元 (cachyos-clonezilla-auto 方式)。SourceForge から Clonezilla Live ISO を選択・ダウンロードして /iso に保存可能 |
| Snapper | snapper スナップショットの一覧・作成・復元 (rollback)・削除、複数一括削除、設定 (保持数など) とサブボリュームの管理 |
| アプリ/設定 | よく使うアプリ (日本語入力・Chrome・Edge・Thunderbird・LibreOffice・VLC・SSH・リモートデスクトップ) のチェック式一括インストールとデスクトップショートカット作成。日本語入力は同梱の `cachyos-mozcjp.sh` を実行。同梱 Ventoy-UI の導入、初期設定 (KDEシステム設定のアニメーションのデスクトップアニメーションを kwinrc で一括無効化する項目。「適用」を押すとすべてのプルダウンを「なし」にしチェックボックスをすべてOffにする。現在のユーザーで自動ログインする項目)、ノートPCの蓋閉じスリープ抑止、pacman ロックファイル削除、simdjson互換ガードの状態表示と手動復旧 |
| AIブラウザ | OpenCode Desktop の導入 (pacman + Tailscale Serve の HTTPS:3379 でテールネット内のみ公開。起動時・定期的な生存チェックと「開く」時の自動再起動で復旧) とペアリングリンク・パスワード表示、最小化で起動する設定、noVNC同時表示、SelfRDP同時表示、DeepAI Code の導入 (AUR `deepai-code-bin` を paru で導入し、このPCのデスクトップセッションで起動)、デスクトップ環境 (AIブラウザ操作用の仮想画面: Xvfb :99 + openbox + Chromium/CDP 9222 + x11vnc/noVNC、ユーザーサービスで自動起動) |
| スピードテスト | Ookla 公式 Speedtest CLI のインストールと、日本のサーバーでの回線速度計測 (下り/上り・Ping・ジッタ・パケットロス・結果 URL を表示) |
| cachy-UI一括管理 | Tailnet内で稼働中のcachy-UI (3355) を自動検出して一覧表示。ピン留めしたサーバーをページ上部に固定表示し、更新間隔 (5秒〜1分) やタブ非表示時の更新停止を設定可能。ホスト名クリックで新しいタブで開く |
| システム操作 | cachy-UIの再起動・アップデート、PC本体の再起動・シャットダウン |

左上の cachy-UI ロゴをクリックすると、サイドバーをアイコン only 表示に切り替えられます (もう一度クリックで戻ります)。

### Limine編集について

- [cachy-isoboot](https://github.com/hirogura/cachyos-isoboot.git) と同じ方式で、ISO から `vmlinuz` / `initramfs` を `/boot/isos/<名前>/` に取り出し、`/boot/limine.conf` の「`/+ISO Boot`」セクションにサブエントリを追加します（同名は上書き更新、変更前は `/root/limine-boot-backups/` にバックアップ）。
- `/iso` (ext4) は同梱の `scripts/create-isopart.sh` を Limine 編集画面からターミナル実行して作成します (外部スクリプトを取得しません)。
- `limine.conf` は即時反映のため `update-grub` のような再生成コマンドは不要です。
- ブートメニューの表示時間 (`timeout`) は 1〜10 秒で変更できます（変更前はバックアップ取得）。
- CachyOS ISO は `desktop` / `kde` / `handheld` / `cli` のエディションから選んでミラーよりダウンロードできます。
- live (Debian/Clonezilla) 方式の制限として、`/iso` が LUKS 暗号化・btrfs サブボリューム配下・xfs/f2fs の場合は起動に失敗します。ext4/vfat または btrfs 既定サブボリューム直下に置いてください（検出時は警告を表示）。

### バックアップ/復元について

[cachyos-clonezilla-auto](https://github.com/hirogura/cachyos-clonezilla-auto.git) と同じ方式の無人バックアップ/復元です。

- **パーティションのみ対応**（LVMは非対応）
- 事前に**保存用パーティション**を用意し、**`/iso` にマウント**しておく必要があります (同梱の `create-isopart.sh` で作成可能)
- `clonezilla-live-*.iso` を `/iso` 直下に配置しておきます。UI から SourceForge の Clonezilla Live stable のバージョン・ISO を選んでダウンロードすることもできます
- イメージ名は `cachyos-YYYY-MM-DD` (同日実行済みなら時刻付き)
- バックアップ/復元時: 次回1回のみ `default_entry` を AutoBackup/AutoRestore に設定し、Live 内 `ocs_prerun`/`ocs_postrun` で通常 (バックアップ時は `linux-cachyos` の番号、例: 2) へ戻し、`remember_last_entry` は no に固定する (yes に戻すと AutoBackup を再選択して無限ループになるため)
- メインのパーティション開始直前の superblock 読み込みに時間がかかることがあるが、partclone が使用中ブロック特定のためファイルシステム全体を走査する仕様であり、対応は困難 (待てば処理自体は成功する)
- `toram` で起動するため RAM に余裕が必要です（目安: 空き 2GB 以上）
- **Secure Boot非対応**のため、無効化しておく必要があります

### アプリ導入について

[cachyos-scripts](https://github.com/hirogura/cachyos-scripts.git) の 3-soft.sh / 4-desktopicon.sh と同じ内容です。

- **アプリのインストール**: 日本語入力 (同梱 `scripts/cachyos-mozcjp.sh` を実行)・Google Chrome / Microsoft Edge (`paru` 経由)・Thunderbird・LibreOffice・VLC・SSH (`sshd` 有効化 + `ufw allow ssh`)・リモートデスクトップ (`krdp`) をチェック式で一括インストールします。
- **デスクトップショートカット**: Chrome / Edge / Thunderbird / LibreOffice (Calc・Writer・Impress) / VLC / Dolphin / KDEシステム設定 / Konsole / KWrite / システムモニタ / アップデート (`pacman -Syu`) のショートカットをチェック式でデスクトップに作成します。
- **Ventoy-UI**: 同梱ソース (`ventoyui/`) を `~/workspace/ventoyui/ventoyui-main` に配置し、systemd サービス (`ventoy-ui`) として登録・起動します。Tailscale Serve 経由 (HTTPS:3363) で利用でき、アプリは別タブで開きます。旧 `/opt/ventoy-ui` もインストール済みとして扱います。
- **DeepAI Code**: AUR `deepai-code-bin` (公式 AppImage を展開し `/opt/deepai-code` へ配置するプロプライエタリパッケージ) を `paru` で導入します。「開く」はこのPCのデスクトップセッションで起動するため、画面は実機または SelfRDP で確認します (Web 公開・Tailscale Serve は行いません)。
- **初期設定**: 「壁紙をBingにする」項目、「デスクトップアニメーションを一括無効化する」項目、「自動ログイン」項目、「スクリーンロックを無効化する」項目、「省電力機能を無効化する」項目、「デスクトップセッションを空のセッションで開始」項目、「Profile-sync-daemonとBpftuneを有効化」項目を用意します。壁紙は「有効」を押すと「壁紙のタイプ」を「今日の写真」、`プロバイダ` を「Bing」に設定し (plasmashell のスクリプトAPI経由、届かない環境では `plasma-org.kde.plasma.desktop-appletsrc` を直接書き換え)、アニメーションは「適用」を押すとすべてのプルダウンを「なし」にし、すべてのチェックボックスをOffにします (`~/.config/kwinrc` の `[Plugins]` を `kwriteconfig6` で書き換え、KWin に再設定を通知)。自動ログインは「有効」を押すと起動時に現在のユーザーで自動ログインするよう設定します (`/etc/plasmalogin.conf` の `[Autologin] User` を現在のユーザーに、`Session` を有効なセッションに設定。SDDM 環境では `/etc/sddm.conf`。次回の起動時から反映)。スクリーンロックは「有効」を押すと「画面を自動的にロックする」を「しない」に設定します (`~/.config/kscreenlockerrc` の `[Daemon] Autolock` を `false`、`Timeout` を `0` に書き換え、`org.kde.screensaver` の `configure` で再読み込み)。省電力は「有効」を押すと「非アクティブ時」を「何もしない」、「自動的に暗くする」と「スクリーンの電源を切る」を「しない」に設定します (すべてのプロファイル、`~/.config/powerdevilrc` を書き換えて powerdevil を再起動)。デスクトップセッションは「有効」を押すと「確認を求める」のチェックを外し、「ログイン時」を「空のセッションで開始」に設定します (`~/.config/ksmserverrc` を書き換え、ログイン時は次回のログインから反映)。Profile-sync-daemonとBpftuneは「有効」を押すとパッケージを導入 (必要時) して両サービスを有効化・開始します (CachyOS Hello の「チューニング」と同じ状態)。個別の設定はPC上で直接変更します。
- **その他の設定**: ノートPCで画面を閉じてもスリープしない設定 (systemd-logind の蓋閉じ動作を `ignore` に変更) と、pacman のロックファイル (`/var/lib/pacman/db.lck`) の削除を切り替えられます。
- **simdjson互換ガード (自動復旧)**: `cachyupdate` で simdjson の SONAME が変わると、旧 SONAME にリンクされた nodejs が起動不可になり、`selfcode` / `easy-lxd` が止まります。再発防止として、simdjson / nodejs の全 pacman トランザクション後に不足ライブラリを確認する ALPM フック (`99-cachyui-simdjson-guard.hook`、setup.sh が導入) と、UI経由の更新API直後の条件付きチェックで、node が必要とする SONAME を含むキャッシュ済み simdjson へ自動で合わせ直し、サービスを再起動します。node が正常なときは何も行いません (旧版へ戻すと逆に壊れるため)。画面上のボタンは壊れている場合のみ同じ復旧を行う保険用の手動実行です。IgnorePkg は設定しません。あわせて、sqlite 更新で LXD (dqlite) が起動時にクラッシュするケースにも対応しています。既知の壊れた組み合わせ (dqlite 1.18.8 以前 × sqlite 3.55.0 など) では、cachy-UI の更新経路がその回だけ sqlite を除外してクラッシュ自体を避けます (IgnorePkg の恒常設定ではなく、dqlite か sqlite の版が変われば再試行して結果を記録します)。UI を経由しない更新では、sqlite / lxd / dqlite のトランザクション後のフック (`99-cachyui-lxd-guard.hook`) と起動時チェック (`cachyui-guard-lxd.service`) で LXD の起動を確認し、クラッシュする場合は LXD データベースをバックアップして旧 sqlite へ戻します。easy-lxd ユニットは `lxd.service` を `After` に含めず、LXD デーモンが落ちていても EasyLXD UI 自体は起動します。

### 同梱アプリ

| アプリ | インストール先 | 内蔵ポート | 表示 |
|--------|----------------|-----------|------|
| selfcode | `~/workspace/selfcode/selfcode-main` | 3339 | 右ペイン (`/selfcode/` プロキシ) |
| Disk Manager | `~/workspace/diskmanager/diskmanager-main` | 3361 | 右ペイン (`/diskmanager/` プロキシ) |
| selfEx | `~/workspace/selfex/selfex-main` | 3362 | 右ペイン (`/selfex/` プロキシ) |
| VM Manager | `~/workspace/vmmanager/vmmanager-main` | 8090 | 右ペイン (`/vmmanager/` プロキシ、noVNC 同梱) |
| Easy LXD | `~/workspace/easylxd/easylxd-main` | 3329 | 右ペイン (`/easylxd/` プロキシ) |
| SelfRDP | `~/workspace/selfrdp/selfrdp-main` | 7171 / 7172 (ループバックのみ) | 「リモート操作」タブに内蔵 |
| Ventoy-UI | `~/workspace/ventoyui/ventoyui-main` | 3363 | 別タブ (Tailscale Serve) |

データ置き場もすべて `~/workspace` 配下に統一しています。

| 用途 | 置き場 |
|------|--------|
| selfcode の設定・メモ・beacon データ | `~/workspace/selfcode/data/` |
| LXD 共有データ (コンテナへマウント) | `~/workspace/lxd-data/` |
| LXD ストレージプール | `~/workspace/easylxd/lxd-pool/` (既存環境は旧 `/opt/lxd-pool` を LXD が参照し続けるため、互換パスとして配置) |
| libvirt の default プール | `~/workspace/vmmanager/vm/` |
| SelfRDP の接続先プロファイル | `~/workspace/selfrdp/selfrdp-data/` |
| Ventoy ダウンロード先 | `~/workspace/ventoyui/ventoy/` |

旧インストール先 (`/opt/lxd-data/selfcode` / `/opt/diskmanager` / `/opt/selfex` / `/opt/vm-manage` / `/opt/easy-lxd` / `/opt/selfrdp` / `/opt/ventoy-ui`) もインストール済みとして扱い、旧データがある環境では自動的に新置き場へ移行します。

**更新の流れ**: このリポジトリのソースを修正してコミット → 各環境で `git pull` → `sudo bash setup.sh` (または UI のセルフアップデート) を実行すると、同梱ソースがインストール先へ自動同期され、各サービスが再起動します。個別に反映したい場合は各タブの「アップデート」ボタン (`sync-*.sh`) を使ってください。`node_modules` / `venv` / `logs` / 生成された設定・シークレットは保持され、外部リポジトリへの取得は行いません。

各アプリ本体にあった上流リポジトリから最新版を取得する更新ボタンは、cachy-UI 側のボタンと競合しないようプロキシ配信時に非表示にしています。

### リモートデスクトップ (VNC / SelfRDP 内蔵) について

- 「リモート操作」タブには「接続先: この PC」カード (SelfRDP/RDP) の上に「VNCで接続」カードがあります。こちらは「アプリ/設定」の「noVNC同時表示」と同じ TigerVNC サーバー (127.0.0.1:5910) を共用し、noVNC をタブ内に埋め込んで接続します。初回のみ tigervnc の導入と VNC パスワードの自動生成 (サーバー側 0600 保存、毎回の入力は不要) をバックエンドが行うため、CachyOS のリモートデスクトップ設定 (krdp など) や SelfRDP の導入なしに手軽に使えます。Wayland では初回のみ画面共有の許可ダイアログがこのPCに表示されることがあるため実機で許可してください (一度許可すれば記憶され、次回以降は PC 再起動後も自動接続。許可するまで noVNC が自動で再接続を試み続けます)。
- 同梱の SelfRDP ソースを `~/workspace/selfrdp/selfrdp-main` に配置します (`install-selfrdp-cachy.sh` が実行)。Devolutions Gateway 本体のバイナリだけは公式リリースから取得します。
- 接続先は **この PC の 127.0.0.1:3389 固定**です。ホスト名や接続方式は UI に出しません (方式は自動判定、描画は軽量化固定)。表示サイズは「縮小して全体表示」(既定・比率維持で拡大なし) / 「ウィンドウに合わせる」 / 「原寸大」から選べます。解像度・表示サイズの選択はブラウザ内に保持されます。
- ユーザー名とパスワードはこの PC のログイン情報 (KRDP の認証) です。パスワードを保存すると認証成功後だけブラウザの localStorage に保持され、git リポジトリやサーバー上のファイルには保存しません。
- **Tailscale Serve の公開ポートは増やしません**。WASM アセットは `/api/remotedesktop/assets/` から、Gateway への WebSocket は `/ws/remotedesktop/jet` から中継するため、ブラウザは cachy-UI と同じ 3355 番だけを見ます。
- SelfRDP 本体は Gateway `:7171` と制御 API `:7172` のループバックだけで動きます。
- RDP サーバー (「アプリ/設定」のリモートデスクトップ = `krdp` など) がこの PC で待受していないと、SelfRDP (RDP) では接続できません (VNC の場合は不要です)。

## インストール

### 前提条件

- CachyOS (Limine ブートローダ、`/boot/limine.conf`)
- Tailscale (未インストールなら `setup.sh` が導入し、`tailscaled.service` を起動します。ログイン自体は `sudo tailscale up` が必要)

### 自動インストール (通常)

```bash
git clone https://github.com/hirogura/cachyui.git
cd cachyui
sudo bash setup.sh
```

または `install.sh` を一時ファイルにダウンロードして実行 (タイムゾーン設定・Tailscale 接続まで自動で行います)。実行後に一時ファイルを削除するので、作業ディレクトリに古いスクリプトは残りません:

```bash
curl -fsSL -o /tmp/cachyui-install.sh https://raw.githubusercontent.com/hirogura/cachyui/main/install.sh
bash /tmp/cachyui-install.sh
rm -f /tmp/cachyui-install.sh
```

オプション:

```bash
sudo bash setup.sh --branch main    # 指定ブランチからインストール (デフォルト: main)
sudo bash setup.sh --no-restart     # デプロイのみ行い、再起動は手動で実施
sudo TAILSCALE_AUTHKEY=tskey-... bash setup.sh  # authkey で非対話ログイン (任意)
```

Tailscale 未ログインの場合は authkey 入力またはブラウザ認証 (`tailscale up`) を試みます。ログインできなくても警告を出してインストールは続行します。serve (HTTPS) 設定だけ後回しになるので、後で `sudo tailscale up` と `sudo tailscale serve --bg --https 3355 http://127.0.0.1:3355` を実行してください。

スクリプトは以下を自動で実行します:

1. pacman 依存パッケージのインストール
2. `cachyui` ユーザーの作成と sudoers の設定
3. GitHub からこのリポジトリを取得して `~/workspace/cachyui/cachyui-main` にデプロイ
4. 個人情報などのデータ用ディレクトリ `~/workspace/cachyui/cachyui-data` を作成 (ワークスペース外、権限 700)
5. systemd サービス (`cachyui.service`) の作成・起動 (127.0.0.1:3355)
6. 同梱アプリのソースをインストール先へ同期 (インストール済みのものだけ)
7. `tailscale serve` の設定 (HTTPS:3355)

### アクセス

Tailscale ネットワーク内のブラウザから:

```
https://YOUR-TAILSCALE-HOSTNAME:3355
```

※LANからはアクセス不可。Tailscale内からのみアクセス可能。

## アンインストール

```bash
git clone https://github.com/hirogura/cachyui.git
cd cachyui
sudo bash uninstall.sh
```

以下のものが削除されます:

- systemd サービス (cachyui.service)
- sudoers 設定 (プライマリユーザー用の `/etc/sudoers.d/<user>-nopasswd`)
- アプリケーション (~/workspace/cachyui/cachyui-main)
- Tailscale serve 設定 (HTTPS:3355)

※ 個人情報などのデータ (`~/workspace/cachyui/cachyui-data`) や各同梱アプリのインストール先・データは保持されます。

## サービス管理

```bash
systemctl status cachyui
sudo systemctl restart cachyui
journalctl -u cachyui -f
sudo systemctl stop cachyui
```

## セキュリティ

- ポート 3355 は **Tailscale 内のみ**で公開
- LAN からはアクセス不可 (アプリ本体は 127.0.0.1 にバインド、`tailscale serve` がTLS終端)
- cachy-UI 本体は root で動作し、各同梱アプリもループバックのみで待ち受けます
- 認証情報・パスワードはブラウザの localStorage にのみ保持し、リポジトリやサーバーのファイルには保存しません
- 「アプリ/設定」の「セキュリティ」カードから、SSH の Tailnet 内限定化・SSH 無効化・KDE Connect の有効/無効を切り替えられます (現在のサービス状態と UFW 許可状態も表示します)

## アーキテクチャ

```
[ブラウザ (Tailscale内)]
    │
    ▼ HTTPS:3355
[Tailscale Serve] ← TLS終端
    │
    ▼ HTTP:127.0.0.1:3355
[FastAPI (cachy-UI)]
    ├── psutil / ss / systemctl / pacman / paru / flatpak
    ├── limine.conf + /boot/isos (Limine編集、同梱 create-isopart.sh)
    ├── Clonezilla Live 取り出しブート (バックアップ/復元)
    ├── snapper (スナップショット管理)
    ├── WebSocket (ターミナル)
    ├── /selfcode/       → selfcode (同梱、HTTP/WebSocket 中継)
    ├── /diskmanager/    → Disk Manager (同梱、HTTP/SSE 中継)
    ├── /selfex/         → selfEx (同梱、HTTP/WebSocket 中継)
    ├── /vmmanager/      → VM Manager + noVNC (同梱、HTTP/SSH WS/websockify 中継)
    ├── /easylxd/        → Easy LXD (同梱、HTTP/SSE/WebSocket 中継)
    └── リモート操作     → SelfRDP (同梱、WASM 配信 / Gateway WebSocket 中継)
                          ※ どれも追加の公開ポートは不要

[別サービス・Tailscale Serve 経由]
    ├── Ventoy-UI :3363  (同梱ソースから導入、別タブで開く)
    └── OpenCode :3379   (opencode serve へのプロキシ。cachy-UI とは別公開)
```

## 開発

```bash
git clone https://github.com/hirogura/cachyui.git
cd cachyui
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 3355 --reload
```

## License

[MIT](LICENSE)
