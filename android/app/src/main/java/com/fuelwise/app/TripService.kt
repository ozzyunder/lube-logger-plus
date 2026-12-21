package com.fuelwise.app

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.bluetooth.BluetoothA2dp
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothClass
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothHeadset
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import org.json.JSONObject
import java.util.concurrent.Executors

/**
 * One foreground service with two modes:
 *  - watching: no GPS, just a Bluetooth listener waiting for a known car's head unit to connect;
 *  - trip: GPS every second + OBD2 polling for that car's vehicle, written to the queue and uploaded each minute.
 * The trip ends a few minutes after the head unit disconnects (so fuel stops don't split it).
 */
class TripService : Service() {
    companion object {
        const val WATCH = "watch"; const val START = "start"; const val CAR_GONE = "car_gone"; const val STOP = "stop"
        const val CHANNEL = "trip"; const val CHANNEL_ALERT = "alerts"; const val NOTE_ID = 1
        @Volatile var state: String = "off"; private set
        @Volatile var info: String = ""; private set

        fun send(ctx: Context, action: String, extra: Intent.() -> Unit = {}): Boolean = try {
            val i = Intent(ctx, TripService::class.java).setAction(action).apply(extra)
            ctx.startForegroundService(i); true
        } catch (e: Exception) {      // Android 12+: not allowed from the background without an exemption
            Notes.alert(ctx, "Tap to start trip logging",
                "Android blocked a background start. Turn off battery optimisation for Fuelwise (or pair the car in the app).",
                Intent(ctx, MainActivity::class.java).setAction(action).apply(extra))
            false
        }

        fun isCarClass(d: BluetoothDevice): Boolean = try {
            val c = d.bluetoothClass?.deviceClass
            c == BluetoothClass.Device.AUDIO_VIDEO_CAR_AUDIO || c == BluetoothClass.Device.AUDIO_VIDEO_HANDSFREE
        } catch (e: SecurityException) { false }
    }

    private lateinit var prefs: Prefs
    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private var trip: String? = null
    private var vehicle: Vehicle? = null
    private var vehicleId: Int? = null
    private var carName = ""
    private var carAddress = ""
    private var obd: ObdReader? = null
    private var obdStatus = "none"
    private var points = 0
    private var samples = 0
    private var lastFix: Location? = null
    private var wake: PowerManager.WakeLock? = null
    private var receiver: BroadcastReceiver? = null
    private val endTrip = Runnable { finishTrip() }
    private val uploadTick = object : Runnable {
        override fun run() { io.execute { Queue.flush(this@TripService) }; main.postDelayed(this, 60_000) }
    }

    private val gps = LocationListener { loc -> onFix(loc) }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        prefs = Prefs(this)
        Notes.channels(this)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            START -> {
                val vid = intent.getIntExtra("vehicle", -1)
                val car = intent.getStringExtra("car") ?: "manual"
                val addr = intent.getStringExtra("address") ?: ""
                if (trip != null && addr.isNotEmpty() && addr == carAddress) main.removeCallbacks(endTrip)   // reconnected
                else if (trip == null) startTrip(if (vid >= 0) vid else null, car, addr)
            }
            CAR_GONE -> if (trip != null && intent.getStringExtra("address") == carAddress) {
                main.removeCallbacks(endTrip)
                main.postDelayed(endTrip, prefs.endGraceSec * 1000L)
                update("Car disconnected: finishing the trip in ${prefs.endGraceSec / 60} min")
            }
            STOP -> if (trip != null) finishTrip() else stopSelfIfIdle(force = true)
            else -> if (trip == null) watch()        // WATCH, boot, or restart by the system
        }
        return START_STICKY
    }

    // ---------------------------------------------------------------- watching
    private fun watch() {
        if (!prefs.watch) { stopSelfIfIdle(force = true); return }
        state = "watching"; info = ""
        foreground(false, "Waiting for your car", "Starts logging when a car you've set up connects by Bluetooth")
        listen()
        checkAlreadyConnected()
    }

    @SuppressLint("MissingPermission")
    private fun listen() {
        if (receiver != null) return
        receiver = object : BroadcastReceiver() {
            override fun onReceive(c: Context, i: Intent) { BtReceiver.handle(c, i) }
        }
        val f = IntentFilter().apply {
            addAction(BluetoothDevice.ACTION_ACL_CONNECTED); addAction(BluetoothDevice.ACTION_ACL_DISCONNECTED)
        }
        if (Build.VERSION.SDK_INT >= 33) registerReceiver(receiver, f, RECEIVER_EXPORTED) else registerReceiver(receiver, f)
    }

    /** The car may already be connected when watching starts (app opened in the car, phone rebooted). */
    @SuppressLint("MissingPermission")
    private fun checkAlreadyConnected() {
        if (!hasBt()) return
        val ad = (getSystemService(BLUETOOTH_SERVICE) as BluetoothManager).adapter ?: return
        for (profile in listOf(BluetoothProfile.A2DP, BluetoothProfile.HEADSET)) {
            ad.getProfileProxy(this, object : BluetoothProfile.ServiceListener {
                override fun onServiceConnected(p: Int, proxy: BluetoothProfile) {
                    proxy.connectedDevices.forEach { d ->
                        prefs.device(d.address, "car")?.let { car ->
                            if (trip == null) startTrip(car.vehicleId, car.name, car.address)
                        }
                    }
                    ad.closeProfileProxy(p, proxy)
                }
                override fun onServiceDisconnected(p: Int) {}
            }, profile)
        }
    }

    // ---------------------------------------------------------------- trip
    @SuppressLint("MissingPermission", "WakelockTimeout")
    private fun startTrip(vid: Int?, car: String, address: String) {
        val id = Queue.now().replace(Regex("[^0-9]"), "").take(14) + "-" + (vid ?: 0)
        trip = id; vehicleId = vid; vehicle = vid?.let { prefs.vehicle(it) }
        carName = car; carAddress = address; points = 0; samples = 0; obdStatus = "none"
        state = "trip"
        Queue.begin(this, id, JSONObject().put("car", car).put("started", Queue.now()).apply { if (vid != null) put("vehicle", vid) })
        foreground(true, "Logging trip: ${vehicle?.name ?: car}", "Starting GPS…")
        wake = (getSystemService(POWER_SERVICE) as PowerManager).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "fuelwise:trip").apply { acquire() }
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED) {
            (getSystemService(LOCATION_SERVICE) as LocationManager)
                .requestLocationUpdates(LocationManager.GPS_PROVIDER, 1000L, 0f, gps, Looper.getMainLooper())
        } else update("No location permission: open Fuelwise to allow it")
        val adapter = vid?.let { prefs.obdFor(it) }
        if (adapter != null && hasBt()) {
            obdStatus = "connecting"
            obd = ObdReader(this, adapter, vehicle,
                onSample = { s -> Queue.append(this, id, "obd", s); samples++ },
                onStatus = { st -> obdStatus = st; Queue.meta(this, id) { it.put("obd", st) }; main.post { refresh() } }
            ).also { it.start() }
        }
        main.postDelayed(uploadTick, 60_000)
    }

    private fun onFix(loc: Location) {
        val id = trip ?: return
        if (loc.hasAccuracy() && loc.accuracy > 50) return
        val prev = lastFix
        // parked with the radio on: keep one fix every 15 s instead of every second
        if (prev != null && loc.speed < 0.5f && loc.time - prev.time < 15_000 && loc.distanceTo(prev) < 10) return
        lastFix = loc
        val o = JSONObject().put("t", Queue.at(loc.time)).put("lat", loc.latitude).put("lon", loc.longitude)
        if (loc.hasSpeed()) o.put("speed_kmh", Math.round(loc.speed * 36) / 10.0)
        if (loc.hasAltitude()) o.put("alt_m", Math.round(loc.altitude * 10) / 10.0)
        if (loc.hasAccuracy()) o.put("acc_m", Math.round(loc.accuracy * 10) / 10.0)
        Queue.append(this, id, "points", o)
        points++
        if (points % 10 == 1) refresh()
    }

    private fun refresh() {
        if (trip == null) return
        val obdText = when {
            obd == null -> "no OBD2 adapter set (estimating fuel)"
            obdStatus == "connected" -> "OBD2 connected · $samples readings"
            else -> "OBD2 $obdStatus"
        }
        info = "$points GPS fixes · $obdText"
        update(info)
    }

    @SuppressLint("MissingPermission")
    private fun finishTrip() {
        val id = trip ?: return
        main.removeCallbacks(endTrip); main.removeCallbacks(uploadTick)
        try { (getSystemService(LOCATION_SERVICE) as LocationManager).removeUpdates(gps) } catch (_: Exception) {}
        obd?.stop(); obd = null
        Queue.meta(this, id) { it.put("ended", true).put("finished", Queue.now()).put("obd", obdStatus) }
        trip = null; lastFix = null
        wake?.let { if (it.isHeld) it.release() }; wake = null
        prefs.lastStatus = "Last trip: $points fixes, $samples OBD readings (${carName})"
        io.execute { if (!Queue.flush(this)) Queue.schedule(this) }
        if (prefs.watch) watch() else stopSelfIfIdle(force = true)
    }

    private fun stopSelfIfIdle(force: Boolean) {
        if (trip != null && !force) return
        state = "off"
        receiver?.let { try { unregisterReceiver(it) } catch (_: Exception) {} }; receiver = null
        stopForeground(STOP_FOREGROUND_REMOVE); stopSelf()
    }

    override fun onDestroy() {
        if (trip != null) finishTrip()
        receiver?.let { try { unregisterReceiver(it) } catch (_: Exception) {} }
        state = "off"
        super.onDestroy()
    }

    // ---------------------------------------------------------------- notification
    private fun hasBt() = Build.VERSION.SDK_INT < 31 ||
        checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) == PackageManager.PERMISSION_GRANTED

    private var title = ""

    private fun foreground(tripMode: Boolean, t: String, text: String) {
        title = t
        val n = Notes.ongoing(this, t, text, tripMode)
        if (Build.VERSION.SDK_INT >= 29) {
            var type = 0
            if (hasBt()) type = type or ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE
            if (tripMode && checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED)
                type = type or ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION
            if (type == 0) type = ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE
            try { startForeground(NOTE_ID, n, type) } catch (e: Exception) {
                Notes.alert(this, "Fuelwise can't run in the background", "Open the app and grant the permissions. (${e.javaClass.simpleName})",
                    Intent(this, MainActivity::class.java))
                stopSelf()
            }
        } else startForeground(NOTE_ID, n)
    }

    private fun update(text: String) {
        getSystemService(NotificationManager::class.java).notify(NOTE_ID, Notes.ongoing(this, title, text, trip != null))
    }
}

object Notes {
    fun channels(ctx: Context) {
        val nm = ctx.getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(TripService.CHANNEL, "Trip logging", NotificationManager.IMPORTANCE_LOW))
        nm.createNotificationChannel(NotificationChannel(TripService.CHANNEL_ALERT, "Needs attention", NotificationManager.IMPORTANCE_DEFAULT))
    }

    fun ongoing(ctx: Context, title: String, text: String, trip: Boolean): Notification {
        val open = PendingIntent.getActivity(ctx, 0, Intent(ctx, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        val b = Notification.Builder(ctx, TripService.CHANNEL).setSmallIcon(R.drawable.ic_notify)
            .setContentTitle(title).setContentText(text).setOngoing(true).setContentIntent(open).setOnlyAlertOnce(true)
        if (trip) {
            val stop = PendingIntent.getService(ctx, 1, Intent(ctx, TripService::class.java).setAction(TripService.STOP),
                PendingIntent.FLAG_IMMUTABLE)
            b.addAction(Notification.Action.Builder(null, "End trip", stop).build())
        }
        return b.build()
    }

    fun alert(ctx: Context, title: String, text: String, intent: Intent, id: Int = 7) {
        channels(ctx)
        val pi = PendingIntent.getActivity(ctx, id, intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        try {
            ctx.getSystemService(NotificationManager::class.java).notify(id, Notification.Builder(ctx, TripService.CHANNEL_ALERT)
                .setSmallIcon(R.drawable.ic_notify).setContentTitle(title).setContentText(text)
                .setStyle(Notification.BigTextStyle().bigText(text)).setAutoCancel(true).setContentIntent(pi).build())
        } catch (_: SecurityException) {}
    }
}
