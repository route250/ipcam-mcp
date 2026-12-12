# WTW-IPW308TTW/BのLANサーバー

Ubuntu上のサーバーから、ブラウザーでの映像表示とパン・チルト操作、Streamable HTTPでのMCP接続を利用できるワン。
対象機の内部モデル識別子は `IPC-G3B2D0-TY` ワン。
通信はローカルLAN内で行い、クラウドAPIは使わないワン。

## カメラ用SDカード

純正のセットアップ用アクセスポイントを起動する状態のカメラと、WPA/WPA2-PSKで接続できるWi-Fiを用意するワン。
カメラとUbuntuを同じIPv4 LANに置き、ルーター側でカメラのインターネット通信を遮断するワン。
SD側のDHCP処理はIPv4アドレスとネットマスクだけを適用するワン。

以下の `SD` はUbuntu上のSDカードのマウント先に置き換えるワン。
既存の `update_script.sh` がある場合は、作業前にカードの内容をバックアップするワン。
`sd-card/` の中身をSDカードの直下へコピーするワン。
ARM用にビルド済みの起動用ヘルパーも同梱しているワン。

```sh
SD=/media/"$USER"/IPCAM
cp -Ri sd-card/. "$SD/"
cp -i "$SD/ipcam.conf.example" "$SD/ipcam.conf"
${EDITOR:-nano} "$SD/ipcam.conf"
sync
```

### SDカードの設定ファイル

SD直下の `ipcam.conf` に、次のように接続先ごとの `WIFI_SSID` と `WIFI_PASSPHRASE` を続けて書くワン。

```ini
TELNET_PASSWORD=replace-with-telnet-password
WIFI_SSID=リビング
WIFI_PASSPHRASE=replace-with-home-passphrase
WIFI_SSID=作業部屋
WIFI_PASSPHRASE=replace-with-office-passphrase
```

空行と行頭の `#` から始まるコメントを使えるワン。
`キー=値` の形式で未対応のキーがあれば、その行を読み飛ばして次の設定を読み込むワン。
`=` の右側は前後のスペースや引用符も値の一部として扱うワン。
SSIDはUTF-8で1〜32バイト、Wi-Fiのパスフレーズは印字可能なASCIIで8〜63文字ワン。
カメラは登録先を同じ優先度で扱い、起動時に電波強度やセキュリティ方式に基づいて接続先を選ぶワン。

疎通を確認したい場合は、`LAN_PROBE_IP=192.168.1.1` の形式でIPv4アドレスを1行1件ずつ指定するワン。
指定した場合は、各Wi-Fiからリスト内の少なくとも1件がpingに応答する必要があるワン。
省略した場合は、DHCPでIPv4アドレスを取得し、デフォルトルートがないことを確認した時点で接続完了とするワン。
DHCPで取得するIPv4アドレスとネットマスクを制限する場合は、`LAN_CIDR=192.168.1.0/24` の形式で指定するワン。
この制限は登録した全SSIDに適用されるワン。

設定は再起動時に読み込むワン。
`ipcam.conf` に書いたWi-Fi、Telnet、音声サンプルレート、マイク入力音量の設定を適用するワン。
書式エラーの場合や `ipcam.conf` がない場合は、Wi-Fi、Telnet、音声サンプルレートの指定をスキップし、マイク入力音量を既定値の `5` に設定して起動を続けるワン。

### 起動と接続確認

`WifiInfo.ipcam-dummy` を使うカードでは、起動時にRAM上へコピーして一時適用するワン。
SDカードのマウント、純正の設定用AP、TuyaのLAN待ち受け（TCP 6668）を確認すると、SDのWi-Fi設定への切り替えに進むワン。
その状態で疎通確認に失敗すると、`ipcam-wifiinfo.disabled` を作り、純正APを待つ方式で再起動するワン。

SDの起動スクリプトはカメラのタイムゾーンを日本時間（`JST-9`、UTC+9）に設定するワン。
5秒間隔で `/tmp/TZ` を確認し、純正アプリが上書きした場合は設定し直すワン。

SDカードをカメラに挿して起動し、ルーターのDHCP割り当て一覧でカメラのIPを確認するワン。
以下は割り当てられたアドレスが `192.168.1.123` の例ワン。

```sh
curl --fail http://192.168.1.123:10081/device_model.txt
```

カメラのTCP 10081は、Wi-FiのIPv4アドレスで `device_model.txt`、`motorPosition`、`Version.txt`、`SysInfo` の4ファイルを配信するワン。
工場初期化直後など、カメラが位置を保存するまでは `/motorPosition` がHTTP 404を返すことがあるワン。
HTTP版は接続確認時の404に対し、短い上下移動を各1回試して再取得するため、起動前に可動範囲を空けるワン。
SDの起動処理が失敗した場合は、電源を切ってSDカードを取り外し、起動し直せるワン。

起動用ヘルパーのCソースを変更した場合は、Ubuntuの `gcc-arm-none-eabi` で同梱バイナリを作り直すワン。

```sh
arm-none-eabi-gcc -Os -marm -march=armv7-a -ffreestanding -static -nostdlib -s \
  -Wl,-e,_start,-Ttext=0x20000,-z,max-page-size=4096 \
  -o sd-card/ipcam-wifi-launch tools/ipcam-wifi-launch.c
```

### 作業用のTelnetログイン

Telnetの認証を設定する場合は、`ipcam.conf` の `TELNET_PASSWORD` に印字可能なASCIIで1〜64文字を指定するワン。
TelnetのパスワードとWi-FiのパスフレーズはSDカードに平文で保存されるワン。

起動時にカメラ内蔵のBusyBoxでパスワードをハッシュ化し、既存Telnetサービスのroot認証に使うワン。
変更は起動中のRAMに適用され、パスワードを変更するときは設定ファイルを編集して再起動するワン。
元の認証に戻すには、`ipcam.conf` の `TELNET_PASSWORD` を削除して再起動するワン。

### 音声サンプルレート

`ipcam.conf` に `AUDIO_SAMPLE_RATE=8000` または `AUDIO_SAMPLE_RATE=16000` を1行書いて再起動すると、マイクとスピーカーが同じサンプルレートに切り替わるワン。
起動時に `/mnt/flash/data/AudioConfig.txt` の `SampleRate` を変更したコピーをRAMから重ねるワン。
この項目を省略した場合は、カメラ本体の `SampleRate` を使うワン。
16 kHzでは、ファームに収録されている8 kHzの起動案内が倍速で再生されるワン。

### カメラマイクの入力音量

`ipcam.conf` に、たとえば `AUDIO_INPUT_VOLUME=3` と1行書いて再起動するワン。
指定できる値は `0`〜`9` の半角数字1桁で、省略すると `5` を使うワン。
起動時にカメラの `/mnt/flash/data/hank_default_parameter.ini` の `[PARAMETER_ITEM]` にある `InPutVolume` にその値を保存するワン。
すでに同じ内容が保存されていれば、ファイルの書き込みを省略するワン。
以前の音声試験でSD直下に `ipcam-audio-local.sh` を置いたカードでは、再起動前にそのファイルを退避するワン。
再起動後は同じINIで `InPutVolume` の値を確認できるワン。実際の入力ゲインは `/proc/umap/acodec` の `LGain(dB)` と `RGain(dB)` で確認できるワン。

## Ubuntuでの起動

Python 3.13、FFmpeg、curlを利用するワン。
設定例のIPv4アドレスとCIDRは自分のLANに合わせて変更するワン。

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
mkdir -p .config
cp ipcam-server.example.json .config/ipcam-server.json
.venv/bin/python -m ipcam_mcp --config .config/ipcam-server.json --port 9928
```

スピーカー再生の送信時刻は、設定の `speaker_l_start_ms`（開始の見積もり、既定180 ms）と `speaker_l_run_ms`（次の240 ms分を送る余裕、既定200 ms）で調整できるワン。後者を小さくすると送信が遅くなり、VAD停止後の鳴り残りを減らせる可能性がある一方、再生中に音が途切れやすくなるワン。

同じUbuntu上のブラウザーで `http://127.0.0.1:9928/` を開くワン。
MCPクライアントの接続先は `http://127.0.0.1:9928/mcp` ワン。
別PCから使う場合は、サーバーのLAN上のIPv4を `--host` に指定するワン。
ホスト名でアクセスする場合は `--allowed-host` も指定するワン。

動体検知と人検知の対象領域をすべて空にするには、`.config/ipcam-server.json` に `"disable_detection_regions": true` を追加してサーバーを起動するワン。
映像の接続・再接続前にLAN経由の `INF55` でカメラに空の領域を保存するワン。
設定を `false` にすると以降の上書きが止まり、領域を使うにはカメラ側で再設定するワン。

systemdのユーザーサービスを使う場合、同梱のユニットは `~/ipcam-mcp` に配置した場合の例ワン。
別の場所で使う場合は、ユニットの `WorkingDirectory` と `ExecStart` を変更するワン。

```sh
mkdir -p ~/.config/systemd/user
cp service/ipcam-server.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ipcam-server.service
```

## 原点復帰

操作画面の「原点復帰」を押すと、カメラが電源投入時と同じ動作を行い、パンとチルトの両軸が動くワン。
原点復帰の直後に右と左へ各0.1秒動かし、停止後のパンとチルトのステップ値を表示するワン。

## ステップと角度を指定して移動

操作画面で「ステップ」または「度」を選び、パンとチルトの目標を入力するワン。
片方を空欄にすると、その軸は開始時の位置を目標とするワン。
MCPの移動ツールは `camera_goto` で、目標を度で指定するワン。
角度指定の目標はパン・チルトともに範囲内の最も近い20°刻みに丸めるワン。例えば31°は40°、9°は0°になるワン。
角度指定では現在角度も同じ方式で丸め、丸めた目標と一致した軸は移動を省略するワン。
MCPで実測角度への復帰などを行う場合は `round_to_20_degrees: false` を指定できるワン。

サーバーは移動後のステップを読み、誤差が20ステップを超える軸を最大3回補正するワン。
同じ軸で方向を反転する指定移動では、パンは300 ms、チルトは390 msを指令時間に足すワン。
移動速度はソースの初期値を使い、方向パッドまたは指定移動の初回で同じ方向のずれが3回続いたときに更新するワン。
初回で許容差に入った移動と、指定移動の補正パルスは速度を変えないワン。
更新値は接続先IPごとにサーバーのメモリーで保持し、再起動時に初期値に戻るワン。

## 音声再生

`GET /session` をSSEで開き、最初の `session` イベントの値を後続のPOSTの `X-Audio-Session` に指定するワン。 互換用の `GET /audio` でも同じセッションが開くワン。
`POST /audio` に8 kHzのモノラルPCMを送ると再生IDが返り、開始、区切り到達、終了をSSEで受け取れるワン。
ヘッダーと一時停止・再開・キャンセルの呼び出し方はサーバー仕様に記載しているワン。[音声再生API](ipcam_mcp/SPEC.md#音声再生)

再生失敗時は、サーバーを動かしているホストで `journalctl --user-unit=ipcam-server.service --since "10 minutes ago"` を実行すると、再生IDとTTS区間番号から合成、接続の開始・再利用、送信、終了を追えるワン。`offset` と `length` は8 kHzの入力サンプル数で、TTS本文、PCMデータ、SSEの認証トークンは再生ログに含めないワン。

WAVファイルを再生するには、サーバーの起動後に次を実行するワン。

```sh
python3 tools/play_wav.py --server http://127.0.0.1:9928 speech.wav
```

CLIは最長60秒のWAVをFFmpegで変換し、サーバーの終了通知を待つワン。
Ctrl+CでCLIを終了するとSSE接続が切れ、サーバーが再生を中止するワン。

## テキストの読み上げ

Web画面の「読み上げ」にテキストを入力して「カメラで読み上げ」を押すワン。

同梱の `tts.sh` は日本語をOpen JTalkで合成し、FFmpegで8 kHz・モノラル・16 bit PCM WAVに変換するワン。
Open JTalkの音素ラベルで末尾の無音が始まる位置を取得し、そこから20 msを残して再生を終えるワン。
`OPEN_JTALK_VOICE` に音声モデルの絶対パスを指定できるワン。`OPEN_JTALK_PITCH` は半音単位の音程調整で、既定値は0、3半音下げる場合は `-3` ワン。
Ubuntuで同梱スクリプトを使うには、FFmpegに加えて次のパッケージを入れるワン。

```sh
sudo apt install open-jtalk open-jtalk-mecab-naist-jdic hts-voice-nitech-jp-atr503-m001
```

別のエンジンを使う場合は、サーバープロセスの環境変数 `IPCAM_TTS_COMMAND` に実行可能なスクリプトの絶対パスを設定するワン。
スクリプトは第1引数のテキストを読み上げ、第2引数のパスにWAVを出力するワン。
キャンセル時に子プロセスも停止するため、スクリプト内のコマンドは同じプロセスグループ内で実行するワン。

`GET /session` のSSE接続を開いたまま、受け取ったセッショントークンを使ってテキストを送るワン。
次の例は再生位置0サンプルと800サンプル（100 ms）で通知を受け取るワン。

```sh
curl --fail http://127.0.0.1:9928/tts \
  -H "X-Audio-Session: $token" \
  -H 'Content-Type: text/plain; charset=utf-8' \
  -H 'X-Audio-Indexes: 0,800' \
  --data-binary 'カメラからのお知らせです。'
```

開始・区切り・終了の通知と一時停止・再開・キャンセルにはPCMと同じAPIを使うワン。
[音声再生API](ipcam_mcp/SPEC.md#音声再生)

## 文字起こし

speech.cppを起動し、サーバー設定の `asr_url` にRealtime WebSocketのURLを指定するワン。
既定は `ws://localhost:9931/v1/realtime` ワン。Pi 4とspeech.cppを別のPCで動かす場合は、Pi 4から接続できるPCのアドレスを指定するワン。

`GET /session` を開くときに `transcribe=1` を追加するワン。次の例ではPi 4のUSBマイクをHaas-jaで文字起こしするワン。

```sh
curl --fail --no-buffer 'http://127.0.0.1:9928/session?transcribe=1&source=usb&model=haas-ja&vad_start_threshold=0.65'
```

同じ接続でTTSの `start`・`index`・`end` と、文字起こしの `transcription_start`・`transcription_result` を受け取れるワン。
TTSのPOSTには、その接続の `session` イベントで受け取ったトークンを使うワン。
TTS再生中の発話開始VADしきい値は `tts_vad_start_threshold` で指定でき、省略時は通常時の `vad_start_threshold` に0.15を足すワン。上限は1.00で、通常時が0.80ならTTS再生中は0.95ワン。
TTSを一時停止するVADしきい値は `tts_pause_vad_threshold` で調整でき、既定値は0.60ワン。
発話の認識結果に文字が入っていれば、再生中と待機中のTTSのキャンセル通知を認識結果より先に送るワン。

テスト用CLIは受け取ったイベントを1行ずつ表示するワン。`--tts` を指定すると同じセッションに読み上げを送るワン。
`--once` を指定すると、対応する発話開始と確定文、および指定したTTSの終了を受信して終了するワン。

```sh
python3 tests/debug/talk_sse_sample.py --server http://pi4.local:9928 \
  --mic camera --vad-start-threshold 0.65 --tts '音声のテストです。' --once
```

[文字起こしAPIと設定一覧](ipcam_mcp/SPEC.md#文字起こし)

## マイク録音

Web画面の「入力」でマイクを選び、「マイクを再生」で音を聴けるワン。
再生中に入力を選び直すと、その画面の再生だけが切り替わるワン。
`.config/ipcam-server.json` の `mic_source` は初期選択とCLIで使う入力を指定し、省略時は `"camera"` でカメラ内蔵マイクを使うワン。
Pi 4のUSBマイクを選択肢に追加するには、同じ設定ファイルに `usb_mic_device` を追加してサーバーを再起動するワン。

```json
{
  "usb_mic_device": "plughw:CARD=Device,DEV=0"
}
```

`usb_mic_device` はサーバー上の `arecord -L` で確認できるALSAのデバイス名ワン。
上の例は `USB PnP Sound Device` を選び、`plughw` が機器の録音レートから8 kHzに変換するワン。
USB入力には `arecord`（Debian系では `alsa-utils`）が必要ワン。
systemdのユーザーサービスで運用している場合は `systemctl --user restart ipcam-server` で設定を反映するワン。

サーバーで指定した既定のマイクを5秒間WAVに保存するには、サーバーの起動後に次を実行するワン。

```sh
.venv/bin/python tools/record_mic.py --server http://127.0.0.1:9928 --seconds 5 mic.wav
```

CLIは `/mic` のWebSocketを購読するワン。
WAVはカメラ入力なら元のサンプルレート（8 kHzまたは16 kHz）、USB入力なら8 kHzで、16 bit・モノラルとして保存するワン。
受信の途中で切断した場合は受信済みの音声をWAVに残し、エラーを返すワン。

### PC・Pi 4・IPカメラの3系統を同時に録音

PCで次のコマンドを実行すると、PCの既定入力とPi 4のサーバーの `usb`・`camera` 入力を並行して読み、3系統すべてで音声が届いてから保存を始めるワン。
PCにはPipeWireの `pw-record` が必要ワン。別の入力を使うときは `wpctl status -n` で入力名を確認し、`--pc-source 入力名` を加えるワン。

```sh
.venv/bin/python tools/record_mics.py recording-01 --server http://pi4.local:9928 --seconds 30
```

`--seconds` を省略するとCtrl+Cまで録音し、停止時点までの音声を保存するワン。出力には未作成のディレクトリを指定するワン。
`pc.pcm`（16 kHz）、`pi4.pcm`（8 kHz）、`ipcam.pcm`（8 kHzまたは16 kHz）は、ヘッダーなしの符号付き16 bit・リトルエンディアン・モノラルPCMワン。
サーバーのノイズ除去はオフで購読するワン。
`recording.json` にサンプルレート、サンプル数、保存開始から最初のフレームがPCに届くまでの時間、Pi 4・IPカメラの連番の不連続回数を記録するワン。
各機器の収音時刻には独立したクロックやバッファーの差があるため、最初のフレームの受信時刻からサンプル単位の位置合わせはできないワン。

端末には、直近1秒に受信した40 ms区間ごとのRMSの最大値を、100 msごとにdBFSで表示するワン。`-inf` は無音、`--` は直近1秒に計算済みの区間がない状態ワン。
入力が切断された場合はその時点までのPCMを残し、エラーを返すワン。

### ノイズ除去

既定のマイクにノイズ除去を使う場合は、無音時のマイクを配信と同じサンプルレートで録音した16 bit・モノラルのWAVを、サーバー設定ファイルと同じディレクトリの `mic-noise-profile.wav` に置いてからサーバーを起動するワン。
別の場所に置く場合は、サーバー起動時に `--mic-noise-profile` で指定できるワン。
CLIの `--denoise` はノイズ除去あり、`--no-denoise` と指定省略時はノイズ除去なしワン。

```sh
.venv/bin/python tools/record_mic.py --denoise --seconds 5 filtered.wav
```

## 自動テスト

サーバーの依存パッケージをインストールした環境で実行するワン。

```sh
.venv/bin/python -m unittest discover -s tests -v
```

[サーバー仕様](ipcam_mcp/SPEC.md)

### 人物観測と画像イベント（任意）

`python -m pip install -r requirements-face.txt` で OpenCV を追加するワン。
サーバー設定ファイルと同じディレクトリに `face/` を作り、次のモデルを置くワン。

| 処理 | モデルファイル |
| --- | --- |
| 顔検出 | [`face_detection_yunet_2023mar.onnx`](https://huggingface.co/opencv/face_detection_yunet) |
| 顔照合 | [`face_recognition_sface_2021dec_int8.onnx`](https://github.com/opencv/opencv_zoo/tree/main/models/face_recognition_sface) |
| 人物検出 | [`yolox_nano.onnx`](https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx) |

既存の `face_detection_yunet_2026may.onnx` があれば、そのファイルを優先するワン。
人物検出には OpenCV DNN で YOLOX-Nano を使うワン。既存環境では上のリンクから `face/yolox_nano.onnx` を追加してサーバーを再起動するワン。検証したファイルの SHA-256 は `c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d` ワン。
人物枠は画面内の面積が画像全体の15%以上（640×360では34,560画素以上）のものを使うワン。人物スコアは新規で0.70以上、追跡中の顔枠または人物枠と一対一で対応した場合は0.45以上が必要ワン。顔枠には15%の制限を適用しないワン。

Webのカメラ操作画面では、映像の下の「認識枠」で表示を切り替えるワン。初期状態はオンで、緑は特定済みの顔、黄は未確定の顔、青は顔が見えない人物を示すワン。各枠に追跡番号（Track）、特定済みの顔には人物番号（ID）も表示するワン。枠はブラウザで重ねるため、配信映像と保存画像には入らないワン。
一度特定した顔は、位置で追跡できている間、照合に失敗しても前の Track と ID を黄色の枠に「再照合中」と表示するワン。再照合中に顔を隠しても、対応する人物枠が1つに決まれば、同じ Track と ID を青い枠に「推定」と表示するワン。顔が戻ると新たに撮れた2枚で照合し、別の人物と確認した場合はその人物の Track と ID に切り替えるワン。
表示中は既存の顔照合と特徴の記録が動作するワン。音声セッションの接続は不要ワン。映像と枠の更新時刻が異なるため、移動中は位置がずれることがあるワン。

`motion=1` で停止後の JPEG、静止中に変化があったときの前後の JPEG、照合済み人物 ID の集合の変化を購読できるワン。
画像差分の確認間隔は既定で0.5秒ワン。既存の設定に `motion_interval_seconds` がある場合は、その値を使うワン。
発話開始時の顔照合と探索を同時に使う場合は、同じ接続に `transcribe=1&face_search=1` を追加するワン。

```sh
curl --no-buffer 'http://127.0.0.1:9928/session?motion=1'
curl --no-buffer 'http://127.0.0.1:9928/session?motion=1&transcribe=1&face_search=1'
```

画像は、イベントに含まれる `url` を `GET` し、最初の `session` イベントの値を `X-Audio-Session` に指定して取得するワン。
画像の参照は最大30秒間有効ワン。
画像の変化と人物 ID の変化は、同じ画像につき1件の `scene_changed` で通知するワン。旧イベント名の `motion_detected` と `people_changed` は通知内の真偽値として使い、同時に起きた場合は両方が `true` になるワン。比較元画像は `before`、現在画像は `frame`（旧 `after`）で参照するワン。
`scene_changed` のパン・チルト角度は実測値、推定値、範囲の両端とも小数第1位までワン。`camera` に画像受信時のパンとチルトを載せるワン。`faces` と、顔が見えない場合の `persons` には、各領域の `box` と `estimated_angles`（中心のパン・チルトと各角度の範囲）を載せるワン。
推定に使用する画角は `horizontal_fov_degrees`（既定77°）と `vertical_fov_degrees`（既定20°）で設定するワン。カメラ位置が取得できない場合、推定角度は `null` ワン。
各イベントのフィールドは [サーバー仕様](ipcam_mcp/SPEC.md#人物観測と画像イベント) に記載しているワン。

同じトラックの2枚から顔の特徴を抽出し、過去の特徴と照合して人物 ID（`face_id`）を返すワン。初めて見る顔には同じ種類の人物 ID を自動発行するワン。
人物 ID と照合用の特徴は設定ファイルと同じディレクトリの `face/identities.sqlite3` に保存し、セッションの終了やサービスの再起動をまたいで再利用するワン。
顔特徴は1件ずつ、画像の受信日時（UTC）と推定した人物 ID を記録するワン。既存の `face_features` は現在の人物 ID を維持して自動更新するワン。複数の特徴を1行に格納した旧 `identities` テーブルは対象外ワン。
同じモデルの保存済み全特徴から最短コサイン距離を求めるワン。通常の照合は `face_match_max_distance`（既定0.50）以下で一致とするワン。`face_sample_min_distance`（既定0.10）以下の特徴がDB内に1件でもあれば追加保存を省くワン。未保存のフレームは重複判定に使わないワン。
単独追跡で顔枠の重なり（IoU）が0.60以上のままなら、最後に確定した人物の登録特徴から距離0.65以内（既定）の特徴を含む2枚で再確認するワン。同じ人物と判定した特徴は通常の照合距離を超えていても重複を除いて保存するワン。
顔の位置が安定したまま直前からの距離が0.50以上（既定）になるか別 ID に変わり、再照合で同一人物と確認した場合は、現在の ID に関係なく再照合の2枚のいずれかから距離0.50以内の特徴を検索し、DB の人物 ID を更新するワン。同時に別の顔で確認された ID は統合しないワン。各行には現在の人物 ID だけを保存するワン。
人物 ID は1から増える連番で、同一人物を区別するために使うワン。通知には `"000001"`、`"000002"` のように6桁になるまで先頭をゼロで埋めた文字列を載せるワン。
`scene_changed` の `faces` では、同じセッション中に同じ `face_id` が再び確定すると、最初にその人物に割り当てた `track_id` を使うワン。追跡が途切れた後、照合が終わるまでは仮の番号が付くことがあるワン。セッションを開始するたびに番号の対応は作り直すワン。

ブラウザでは「音声認識」の **開始** を押すと、選択中のマイクで文字起こしを始めるワン。発話を検出するとマイクアイコンが変わり、認識結果が届くと直近のテキストをその下に出すワン。読み上げボタンとは同じセッションを共用するワン。別のクライアントがセッションを使用中なら、終了してから開始するワン。
