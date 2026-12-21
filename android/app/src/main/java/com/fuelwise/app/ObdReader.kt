package com.fuelwise.app

import android.bluetooth.BluetoothManager
import android.content.Context
import android.util.Log
import org.json.JSONObject

/**
 * Background thread: connect to the vehicle's OBD2 adapter, initialise the ELM327, find the supported PIDs
 * and poll them. Fast PIDs (speed, rpm, fuel rate/MAF) every loop, slow ones (fuel level, coolant,
 * odometer, voltage) every ~10 s. Each loop emits one sample (JSON, ~every 2 s).
 */
class ObdReader(
    private val ctx: Context,
    private val adapter: Device,
    private val vehicle: Vehicle?,
    private val onSample: (JSONObject) -> Unit,
    private val onStatus: (String) -> Unit,
) {
    @Volatile private var running = false
    private var thread: Thread? = null
    private var link: ObdLink? = null

    fun start() {
        running = true
        thread = Thread({ loop() }, "obd").apply { isDaemon = true; start() }
    }

    fun stop() {
        running = false
        link?.close()
        thread?.interrupt()
    }

    private fun loop() {
        var attempt = 0
        while (running) {
            try {
                onStatus(if (attempt == 0) "connecting" else "reconnecting")
                val bt = (ctx.getSystemService(Context.BLUETOOTH_SERVICE) as BluetoothManager).adapter
                link = if (adapter.ble) BleLink.open(ctx, bt, adapter.address) else SppLink.open(bt, adapter.address)
                poll(link!!)
            } catch (e: InterruptedException) {
                break
            } catch (e: Exception) {
                Log.w("fuelwise", "OBD: ${e.message}")
                onStatus("not found")
            } finally {
                link?.close(); link = null
            }
            attempt++
            // adapter not plugged in / car off: back off, but keep trying while the trip lasts
            try { Thread.sleep(minOf(60_000L, 5_000L * attempt)) } catch (e: InterruptedException) { break }
        }
    }

    private fun poll(l: ObdLink) {
        for (c in Elm.INIT) { l.send(c, if (c == "ATZ") 3000 else 1500); if (c == "ATZ") Thread.sleep(500) }
        val sup = mutableSetOf<Int>()
        for (base in listOf(0x00, 0x20, 0x40, 0x60, 0x80, 0xA0)) {
            val req = "01%02X".format(base)
            val d = Elm.payload(l.send(req, if (base == 0) 8000 else 2000), req) ?: break   // first one may search protocols
            val s = Elm.supported(d, base)
            sup += s
            if ((base + 0x20) !in s) break
        }
        if (sup.isEmpty()) { onStatus("no data (ignition off?)"); throw IllegalStateException("no PIDs") }
        onStatus("connected")
        val fast = listOf(0x0D, 0x0C, 0x5E, 0x10, 0x04, 0x0B).filter { it in sup }
        val slow = listOf(0x2F, 0x05, 0x0F, 0x42, 0xA6).filter { it in sup }
        val custom = vehicle?.fuelCommand?.takeIf { it.isNotBlank() && vehicle.fuelFormula.isNotBlank() }
        var n = 0
        var fails = 0
        while (running) {
            val t0 = System.currentTimeMillis()
            val vals = mutableMapOf<Int, Double>()
            val pids = if (n % 5 == 0) fast + slow else fast
            for (pid in pids) {
                val req = "01%02X".format(pid)
                val v = Elm.payload(l.send(req, 1000), req)?.let { Elm.value(pid, it) }
                if (v != null) vals[pid] = v
            }
            var customFuel: Double? = null
            if (custom != null && n % 5 == 0) customFuel = readCustom(l, custom)
            if (vals.isEmpty() && customFuel == null) {
                if (++fails >= 5) { onStatus("no data (ignition off?)"); throw IllegalStateException("adapter silent") }
            } else {
                fails = 0
                onSample(sample(vals, customFuel))
            }
            n++
            val wait = 2000 - (System.currentTimeMillis() - t0)
            if (wait > 0) Thread.sleep(wait)
        }
    }

    /** e.g. "ATSH7C0;2129": all but the last part are setup commands, the last is the request. */
    private fun readCustom(l: ObdLink, cmd: String): Double? {
        val parts = cmd.split(';').map { it.trim() }.filter { it.isNotEmpty() }
        if (parts.isEmpty()) return null
        parts.dropLast(1).forEach { l.send(it, 1000) }
        val req = parts.last()
        val d = Elm.payload(l.send(req, 1500), req)
        if (parts.size > 1) { l.send("ATSH7DF", 1000) }        // back to the broadcast header for mode 01
        return d?.let { Elm.formula(vehicle!!.fuelFormula, it) }
    }

    private fun sample(v: Map<Int, Double>, customFuel: Double?): JSONObject {
        val o = JSONObject().put("t", Queue.now())
        fun put(k: String, x: Double?) { if (x != null && x.isFinite()) o.put(k, Math.round(x * 100) / 100.0) }
        put("speed_kmh", v[0x0D]); put("rpm", v[0x0C]); put("maf_gps", v[0x10]); put("load_pct", v[0x04])
        put("map_kpa", v[0x0B]); put("coolant_c", v[0x05]); put("intake_c", v[0x0F]); put("voltage", v[0x42])
        put("odometer", v[0xA6])
        val rate = v[0x5E] ?: if (vehicle?.diesel == false) v[0x10]?.let { Elm.petrolRateFromMaf(it) } else null
        put("fuel_rate_lph", rate)
        if (customFuel != null) {
            if (vehicle?.fuelUnit == "L") put("fuel_litres", customFuel) else put("fuel_pct", customFuel)
        } else put("fuel_pct", v[0x2F])
        return o
    }
}
