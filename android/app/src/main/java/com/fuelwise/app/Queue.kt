package com.fuelwise.app

import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.ComponentName
import android.content.Context
import android.os.Build
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.Executors

/**
 * Trips are written to disk first (one folder per trip: meta.json, points.jsonl, obd.jsonl) and uploaded
 * in batches, so nothing is lost without signal or when the server is only reachable at home / on VPN.
 */
object Queue {
    private val lock = Any()
    private val iso = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US).apply { timeZone = TimeZone.getTimeZone("UTC") }

    fun now(): String = synchronized(iso) { iso.format(Date()) }
    fun at(ms: Long): String = synchronized(iso) { iso.format(Date(ms)) }

    private fun root(ctx: Context) = File(ctx.filesDir, "trips").apply { mkdirs() }

    fun begin(ctx: Context, trip: String, meta: JSONObject) = synchronized(lock) {
        File(root(ctx), trip).apply { mkdirs() }.resolve("meta.json").writeText(meta.toString())
    }

    fun meta(ctx: Context, trip: String, update: (JSONObject) -> Unit) = synchronized(lock) {
        val f = File(File(root(ctx), trip), "meta.json")
        if (f.exists()) { val m = JSONObject(f.readText()); update(m); f.writeText(m.toString()) }
    }

    fun append(ctx: Context, trip: String, kind: String, o: JSONObject) = synchronized(lock) {
        File(File(root(ctx), trip).apply { mkdirs() }, "$kind.jsonl").appendText(o.toString() + "\n")
    }

    fun pending(ctx: Context): Int = synchronized(lock) { root(ctx).listFiles()?.size ?: 0 }

    private fun sent(dir: File, kind: String) = File(dir, "$kind.sent").let { if (it.exists()) it.readText().trim().toIntOrNull() ?: 0 else 0 }
    private fun lines(dir: File, kind: String) = File(dir, "$kind.jsonl").let { if (it.exists()) it.readLines().filter { l -> l.isNotBlank() } else emptyList() }

    /** Upload everything waiting. Returns true when the queue is empty afterwards. */
    fun flush(ctx: Context): Boolean {
        val prefs = Prefs(ctx)
        if (prefs.server.isBlank()) return false
        val dirs = synchronized(lock) { root(ctx).listFiles()?.sortedBy { it.name } ?: emptyList() }
        for (dir in dirs) {
            while (true) {
                val (meta, pts, obd, ps, os) = synchronized(lock) {
                    val m = File(dir, "meta.json").let { if (it.exists()) JSONObject(it.readText()) else JSONObject() }
                    val p = lines(dir, "points"); val o = lines(dir, "obd")
                    Batch(m, p, o, sent(dir, "points"), sent(dir, "obd"))
                }
                val np = pts.drop(ps).take(1500)
                val no = obd.drop(os).take(1500)
                val ended = meta.optBoolean("ended")
                val last = ended && ps + np.size >= pts.size && os + no.size >= obd.size
                if (np.isEmpty() && no.isEmpty() && !last) break
                val body = JSONObject()
                    .put("device", prefs.deviceId).put("device_name", Build.MODEL).put("app_version", BuildConfigVersion.NAME)
                    .put("trip", dir.name).put("car", meta.optString("car")).put("obd", meta.optString("obd"))
                    .put("points", JSONArray(np.map { JSONObject(it) })).put("samples", JSONArray(no.map { JSONObject(it) }))
                    .put("ended", last)
                if (meta.has("vehicle")) body.put("vehicle_id", meta.getInt("vehicle"))
                val code = post(prefs, "/api/app/upload", body)
                if (code !in 200..299) {
                    prefs.lastStatus = "Upload failed (HTTP $code); will retry"
                    return false
                }
                synchronized(lock) {
                    File(dir, "points.sent").writeText((ps + np.size).toString())
                    File(dir, "obd.sent").writeText((os + no.size).toString())
                }
                if (last) { synchronized(lock) { dir.deleteRecursively() }; break }
            }
        }
        prefs.lastStatus = "Uploaded ${now().substring(0, 16).replace('T', ' ')} UTC"
        return synchronized(lock) {
            (root(ctx).listFiles() ?: emptyArray()).none { d ->
                val ended = File(d, "meta.json").let { f -> f.exists() && JSONObject(f.readText()).optBoolean("ended") }
                ended || lines(d, "points").size > sent(d, "points") || lines(d, "obd").size > sent(d, "obd")
            }
        }
    }

    private data class Batch(val meta: JSONObject, val pts: List<String>, val obd: List<String>, val ps: Int, val os: Int)

    fun post(prefs: Prefs, path: String, body: JSONObject): Int = try {
        val c = URL(prefs.server + path).openConnection() as HttpURLConnection
        c.requestMethod = "POST"; c.connectTimeout = 15000; c.readTimeout = 60000; c.doOutput = true
        c.setRequestProperty("Content-Type", "application/json")
        if (prefs.key.isNotBlank()) c.setRequestProperty("X-Fuelwise-Key", prefs.key)
        c.outputStream.use { it.write(body.toString().toByteArray()) }
        val code = c.responseCode
        if (code !in 200..299) Log.w("fuelwise", "upload $code: ${c.errorStream?.bufferedReader()?.readText()?.take(300)}")
        c.disconnect(); code
    } catch (e: Exception) { Log.w("fuelwise", "upload: ${e.message}"); -1 }

    fun get(prefs: Prefs, path: String): Pair<Int, String> = try {
        val c = URL(prefs.server + path).openConnection() as HttpURLConnection
        c.connectTimeout = 10000; c.readTimeout = 20000
        if (prefs.key.isNotBlank()) c.setRequestProperty("X-Fuelwise-Key", prefs.key)
        val code = c.responseCode
        val text = (if (code in 200..299) c.inputStream else c.errorStream)?.bufferedReader()?.readText() ?: ""
        c.disconnect(); code to text
    } catch (e: Exception) { -1 to (e.message ?: e.javaClass.simpleName) }

    /** Let the system upload leftovers once there is a network (survives the app being closed). */
    fun schedule(ctx: Context) {
        val js = ctx.getSystemService(JobScheduler::class.java)
        js.schedule(JobInfo.Builder(42, ComponentName(ctx, UploadJob::class.java))
            .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
            .setBackoffCriteria(5 * 60_000L, JobInfo.BACKOFF_POLICY_EXPONENTIAL)
            .setPersisted(true).build())
    }
}

object BuildConfigVersion { const val NAME = "0.2.0" }

class UploadJob : JobService() {
    private val exec = Executors.newSingleThreadExecutor()
    override fun onStartJob(params: JobParameters): Boolean {
        exec.execute {
            val done = Queue.flush(this)
            jobFinished(params, !done && Queue.pending(this) > 0)
        }
        return true
    }
    override fun onStopJob(params: JobParameters) = true
}
