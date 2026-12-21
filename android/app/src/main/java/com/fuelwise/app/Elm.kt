package com.fuelwise.app

/**
 * ELM327 protocol logic, independent of the Bluetooth transport (so it can be unit tested).
 * Standard OBD2 mode 01 PIDs plus an optional custom request for cars (e.g. older Toyota diesels) whose
 * fuel level isn't on PID 2F.
 */
object Elm {
    val INIT = listOf("ATZ", "ATE0", "ATL0", "ATS0", "ATH0", "ATAT1", "ATSP0")

    /** Clean a raw reply: drop echo, prompt, spaces, "SEARCHING...", and split into lines. */
    fun lines(raw: String): List<String> = raw.replace(">", "").split('\r', '\n')
        .map { it.replace(" ", "").trim().uppercase() }
        .filter { it.isNotEmpty() && !it.startsWith("SEARCHING") && it != "OK" }

    fun noData(raw: String): Boolean {
        val r = raw.uppercase()
        return listOf("NODATA", "NO DATA", "ERROR", "UNABLE", "STOPPED", "?", "BUS", "CAN ERROR").any { r.contains(it) }
    }

    /** Data bytes after the reply header for a request like "010D" (reply 410D..) or "2129" (6129..). */
    fun payload(raw: String, request: String): IntArray? {
        if (noData(raw)) return null
        val req = request.uppercase().replace(" ", "")
        if (req.length < 2) return null
        val mode = req.substring(0, 2).toInt(16) + 0x40
        val header = "%02X".format(mode) + req.substring(2)
        for (l in lines(raw)) {
            // with multiple ECUs answering, take the first line carrying the header
            val i = l.indexOf(header)
            if (i < 0) continue
            val hex = l.substring(i + header.length)
            if (hex.length < 2 || hex.any { !it.isLetterOrDigit() }) continue
            return IntArray(hex.length / 2) { hex.substring(2 * it, 2 * it + 2).toInt(16) }
        }
        return null
    }

    /** Supported PIDs from the 0100/0120/... bitmaps (base = 0x00, 0x20, ...). */
    fun supported(bitmap: IntArray, base: Int): Set<Int> {
        val out = mutableSetOf<Int>()
        for (i in 0 until minOf(4, bitmap.size)) for (b in 0 until 8)
            if (bitmap[i] and (0x80 shr b) != 0) out.add(base + i * 8 + b + 1)
        return out
    }

    fun value(pid: Int, d: IntArray): Double? {
        if (d.isEmpty()) return null
        val a = d[0].toDouble()
        val b = if (d.size > 1) d[1].toDouble() else 0.0
        return when (pid) {
            0x04 -> a * 100 / 255                         // engine load %
            0x05 -> a - 40                                // coolant °C
            0x0B -> a                                     // MAP kPa
            0x0C -> if (d.size > 1) (256 * a + b) / 4 else null   // rpm
            0x0D -> a                                     // speed km/h
            0x0F -> a - 40                                // intake °C
            0x10 -> if (d.size > 1) (256 * a + b) / 100 else null // MAF g/s
            0x2F -> a * 100 / 255                         // fuel level %
            0x42 -> if (d.size > 1) (256 * a + b) / 1000 else null // module voltage
            0x5E -> if (d.size > 1) (256 * a + b) / 20 else null  // fuel rate L/h
            0xA6 -> if (d.size >= 4) (((d[0].toLong() shl 24) or (d[1].toLong() shl 16) or
                    (d[2].toLong() shl 8) or d[3].toLong()) / 10.0) else null    // odometer km
            else -> null
        }
    }

    /** Petrol only: fuel flow from mass air flow at stoichiometric (14.7:1, 745 g/L). Diesel runs lean: no. */
    fun petrolRateFromMaf(mafGs: Double): Double = mafGs * 3600 / (14.7 * 745)

    /** Evaluate a small formula over reply bytes A, B, C, D...: numbers, + - * /, parentheses. */
    fun formula(expr: String, d: IntArray): Double? = try {
        Formula(expr.replace(" ", "").uppercase(), d).parse()
    } catch (e: Exception) { null }

    private class Formula(val s: String, val d: IntArray) {
        var i = 0
        fun parse(): Double { val v = sum(); require(i == s.length); return v }
        fun sum(): Double {
            var v = prod()
            while (i < s.length && (s[i] == '+' || s[i] == '-')) { val op = s[i++]; val r = prod(); v = if (op == '+') v + r else v - r }
            return v
        }
        fun prod(): Double {
            var v = atom()
            while (i < s.length && (s[i] == '*' || s[i] == '/')) { val op = s[i++]; val r = atom(); v = if (op == '*') v * r else v / r }
            return v
        }
        fun atom(): Double {
            require(i < s.length)
            val c = s[i]
            if (c == '(') { i++; val v = sum(); require(s[i] == ')'); i++; return v }
            if (c == '-') { i++; return -atom() }
            if (c in 'A'..'H') { i++; return d[c - 'A'].toDouble() }
            val st = i
            while (i < s.length && (s[i].isDigit() || s[i] == '.')) i++
            require(i > st)
            return s.substring(st, i).toDouble()
        }
    }
}
