package com.fuelwise.app

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.app.DownloadManager
import android.content.ContentValues
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.net.Uri
import android.os.Environment
import android.provider.MediaStore
import android.speech.tts.TextToSpeech
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.GeolocationPermissions
import android.webkit.JavascriptInterface
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import java.util.Locale

/**
 * One web app (Fuelwise, the navigator, LubeLogger) in a WebView that stays alive while you switch tabs, so
 * navigation keeps running. Adds what a plain WebView lacks: GPS for the page, photo/PDF upload with the
 * camera, spoken directions (Android text-to-speech) and keeping the screen on while navigating.
 */
@SuppressLint("SetJavaScriptEnabled")
class WebTab(private val act: Activity, val name: String, private val host: () -> String?) {
    val view = WebView(act)
    private var loadedUrl: String? = null
    private var tts: TextToSpeech? = null
    private var ttsReady = false
    var fileCallback: ValueCallback<Array<Uri>>? = null
    var cameraUri: Uri? = null

    init {
        with(view.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            setGeolocationEnabled(true)
            mediaPlaybackRequiresUserGesture = false
            mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            userAgentString = "$userAgentString FuelwiseApp/${BuildConfigVersion.NAME}"
        }
        CookieManager.getInstance().setAcceptThirdPartyCookies(view, true)
        view.addJavascriptInterface(Bridge(), "FuelwiseNative")
        view.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(v: WebView, req: WebResourceRequest): Boolean {
                val u = req.url
                val ours = host()?.let { Uri.parse(it).host }
                if (u.scheme in listOf("http", "https") && (ours == null || u.host == ours)) return false
                // other sites (OpenStreetMap links, maps apps, tel:, mailto:) open outside the app
                try { act.startActivity(Intent(Intent.ACTION_VIEW, u)) } catch (_: Exception) {}
                return true
            }

            override fun onPageStarted(v: WebView, url: String?, favicon: Bitmap?) { inject() }
            override fun onPageFinished(v: WebView, url: String?) { inject() }

            override fun onReceivedError(v: WebView, req: WebResourceRequest, err: WebResourceError) {
                if (!req.isForMainFrame) return
                val msg = err.description?.toString() ?: "error"
                v.loadDataWithBaseURL(null, offlinePage(msg), "text/html", "utf-8", req.url.toString())
            }
        }
        view.webChromeClient = object : WebChromeClient() {
            override fun onGeolocationPermissionsShowPrompt(origin: String, cb: GeolocationPermissions.Callback) {
                val ok = act.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED
                if (!ok) act.requestPermissions(arrayOf(Manifest.permission.ACCESS_FINE_LOCATION), 11)
                cb.invoke(origin, ok, ok)
            }

            override fun onShowFileChooser(w: WebView, cb: ValueCallback<Array<Uri>>, p: FileChooserParams): Boolean {
                fileCallback?.onReceiveValue(null)
                fileCallback = cb
                val pick = p.createIntent().apply { addCategory(Intent.CATEGORY_OPENABLE) }
                val extras = mutableListOf<Intent>()
                if (android.os.Build.VERSION.SDK_INT >= 29 && p.acceptTypes.any { it.isEmpty() || it.startsWith("image") }) {
                    // the camera writes straight into the gallery (MediaStore), no file provider needed
                    cameraUri = act.contentResolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, ContentValues().apply {
                        put(MediaStore.Images.Media.DISPLAY_NAME, "fuelwise_${System.currentTimeMillis()}.jpg")
                        put(MediaStore.Images.Media.MIME_TYPE, "image/jpeg")
                        put(MediaStore.Images.Media.RELATIVE_PATH, Environment.DIRECTORY_PICTURES + "/Fuelwise")
                    })
                    cameraUri?.let { extras += Intent(MediaStore.ACTION_IMAGE_CAPTURE).putExtra(MediaStore.EXTRA_OUTPUT, it) }
                }
                val chooser = Intent.createChooser(pick, "Invoice or receipt").putExtra(Intent.EXTRA_INITIAL_INTENTS, extras.toTypedArray())
                return try { act.startActivityForResult(chooser, FILE_REQ); true } catch (e: Exception) { fileCallback = null; false }
            }
        }
        view.setDownloadListener { url, ua, cd, mime, _ ->
            try {
                val name = URLUtil.guessFileName(url, cd, mime)
                val req = DownloadManager.Request(Uri.parse(url)).setMimeType(mime)
                    .addRequestHeader("Cookie", CookieManager.getInstance().getCookie(url) ?: "")
                    .addRequestHeader("User-Agent", ua)
                    .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                    .setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name)
                act.getSystemService(DownloadManager::class.java).enqueue(req)
            } catch (_: Exception) {}
        }
    }

    fun onFileResult(resultCode: Int, data: Intent?) {
        val cb = fileCallback ?: return
        fileCallback = null
        var uris: Array<Uri>? = WebChromeClient.FileChooserParams.parseResult(resultCode, data)
        if (resultCode == Activity.RESULT_OK && (uris == null || uris.isEmpty()) && cameraUri != null) uris = arrayOf(cameraUri!!)
        else if (cameraUri != null && (uris == null || cameraUri !in uris)) {
            try { act.contentResolver.delete(cameraUri!!, null, null) } catch (_: Exception) {}   // unused photo slot
        }
        cameraUri = null
        cb.onReceiveValue(uris)
    }

    /** Load (or reload if the address changed). */
    fun show(path: String) {
        val base = host() ?: return
        val url = base.trimEnd('/') + path
        if (url != loadedUrl) { loadedUrl = url; view.loadUrl(url) }
    }

    fun reload() { loadedUrl?.let { view.loadUrl(it) } }

    /** Polyfills: spoken directions and screen wake lock through the app (WebView has neither). */
    private fun inject() {
        view.evaluateJavascript("""
            (function(){
              if (window.__fwNative) return; window.__fwNative = true;
              function U(t){ this.text = t; this.lang = 'en-AU'; this.rate = 1; }
              try { Object.defineProperty(window, 'SpeechSynthesisUtterance', {value: U, configurable: true, writable: true}); } catch(e) {}
              var synth = { speaking: false, pending: false, paused: false,
                speak: function(u){ FuelwiseNative.speak(String(u.text||''), String(u.lang||'en-AU'), Number(u.rate||1)); },
                cancel: function(){ FuelwiseNative.stop(); }, pause: function(){}, resume: function(){},
                getVoices: function(){ return []; }, addEventListener: function(){} };
              try { Object.defineProperty(window, 'speechSynthesis', {value: synth, configurable: true}); } catch(e) {}
              var wl = { request: function(){ FuelwiseNative.keepAwake(true);
                  return Promise.resolve({ released: false, release: function(){ FuelwiseNative.keepAwake(false); return Promise.resolve(); },
                                           addEventListener: function(){} }); } };
              try { Object.defineProperty(navigator, 'wakeLock', {value: wl, configurable: true}); } catch(e) {}
            })();
        """.trimIndent(), null)
    }

    private fun offlinePage(msg: String) = """
        <html><head><meta name="viewport" content="width=device-width,initial-scale=1">
        <style>body{font-family:sans-serif;padding:24px;background:#111;color:#ddd}button{font-size:18px;padding:10px 18px}</style></head>
        <body><h2>$name isn't reachable</h2><p>${msg.replace("<", "&lt;")}</p>
        <p>Away from home, the phone needs the VPN (or the reverse proxy) to reach your server. Trips are still logged and
        upload later.</p><button onclick="location.reload()">Try again</button></body></html>
    """.trimIndent()

    inner class Bridge {
        @JavascriptInterface
        fun speak(text: String, lang: String, rate: Double) {
            act.runOnUiThread {
                val t = tts ?: TextToSpeech(act) { st -> ttsReady = st == TextToSpeech.SUCCESS; if (ttsReady) say(text, lang, rate) }.also { tts = it }
                if (ttsReady) say(text, lang, rate)
                tts = t
            }
        }

        @JavascriptInterface fun stop() { act.runOnUiThread { tts?.stop() } }

        @JavascriptInterface
        fun keepAwake(on: Boolean) {
            act.runOnUiThread {
                if (on) act.window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                else act.window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            }
        }
    }

    private fun say(text: String, lang: String, rate: Double) {
        val t = tts ?: return
        t.language = Locale.forLanguageTag(lang)
        t.setSpeechRate(rate.toFloat())
        t.speak(text, TextToSpeech.QUEUE_ADD, null, "fw${System.nanoTime()}")
    }

    fun destroy() { tts?.shutdown(); view.destroy() }

    companion object { const val FILE_REQ = 31 }
}
