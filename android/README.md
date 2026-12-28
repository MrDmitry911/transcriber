# Транскрибатор для Android

Диктофон, который сразу превращает речь в текст. Работает без интернета (модель GigaAM-v4, 247 МБ, скачивается один раз).
Android 10+, arm64. APK — в ветке `android-apk`.

- `core/` — распознавание, VAD, нарезка на фразы, абзацы. Без Android: проверяется на компьютере.
- `app/` — запись в фоне (`RecorderService`), экраны, кнопка в шторке (`RecordTile`), вторая иконка «Быстрая запись»
  (`QuickRecord`), хранение и выгрузка в «Документы/Транскрибатор» (`Store`), обновления (`Updater`).

Звук собеседника в звонках (Telegram, WhatsApp, Zoom) Android сторонним приложениям не отдаёт.

## Сборка и проверка
```
export ANDROID_HOME=/opt/android LC_ALL=C.UTF-8     # platforms;android-35, build-tools;35.0.0; Gradle 8.14
gradle :core:test -Dmodels=<папка с моделями> -Dexpect=<эталон.tsv> -Dwav=a.wav
gradle :app:testDebugUnitTest -Dencoder=<v4_rnnt_encoder.int8.onnx> -Dwav=a.wav -Dshots=<папка для снимков>
gradle :app:assembleRelease
```
Эталон `expect.tsv` (файл, начало, конец, текст) снимать с предобработкой `gigaam_v4.onnx`, а не с numpy-вариантом onnx-asr: они чуть расходятся.

## Выпуск версии
1. Поднять `versionCode` и `versionName` в `app/build.gradle.kts`.
2. Подписать ТЕМ ЖЕ ключом: `signing.properties` + `transcriber.jks` хранятся у владельца, в репозиторий их класть нельзя.
   С другим ключом обновление не установится поверх старой версии.
3. В ветку `android-apk` положить `transcriber-X.Y.apk` и `latest.json` (`version`, `file`, `sha256`), прошлый APK убрать;
   ветка состоит из одного коммита (force push), чтобы репозиторий не рос. Приложение найдёт версию само.
