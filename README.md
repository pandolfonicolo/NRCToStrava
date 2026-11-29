# NRCToStrava

A local app for moving Nike Run Club activity history to Strava. It converts runs with GPS into TCX files and keeps their recorded start times and trackpoints. It runs in your browser on localhost.

## Start the app

Install Python 3.9 or later from [python.org](https://www.python.org/downloads/) or use a compatible Python installation you already have. The app uses only the Python standard library.

Download or clone this repository and open its folder. On macOS, you can double-click **Open NRCToStrava.command**. From a terminal in the project folder, run:

    python3 -B start.py

On Windows, run:

    py -3 -B start.py

The app opens in your browser. If needed, copy the local address printed in the terminal into the browser. Press **Ctrl+C** in the terminal to stop it.

## Try it with a sample run

1. Open **Import an existing archive** and choose [examples/sample-run.json](examples/sample-run.json). This is synthetic test data.
2. Click **Prepare runs**. The result should show one run ready.
3. Click **Download TCX ZIP**. The archive contains one TCX file.

## Move your own runs

- **Nike access token.** Paste a current token for your own Nike session and click **Fetch runs**. The in-app guide explains where to look in your browser. This uses an undocumented Nike endpoint. Token availability and endpoint behavior can change.
- **Nike data archive.** Request your archive through Nike account privacy settings or [Nike’s privacy form](https://www.nike.com/help/privacy). Under **Import an existing archive**, choose a ZIP with supported JSON or TCX files, or select the files directly. Routes require GPS data in the export.
- **Strava.** Unzip the TCX download and select the TCX files in [Strava’s file uploader](https://www.strava.com/upload/select). For direct batch uploads, use your own Strava API app and a [refresh token with activity write access](https://developers.strava.com/docs/authentication/#requestingaccess). Direct uploads are private.

The app holds credentials in memory and removes its temporary run files on normal exit. It saves a local log in **.nrc-data/** if you use direct Strava uploads, so a batch can resume. This tool is independent of Nike and Strava.

The project began as a personal migration based on [opierre’s NRCToStrava](https://github.com/opierre/NRCToStrava). This repository contains the separate local app.
