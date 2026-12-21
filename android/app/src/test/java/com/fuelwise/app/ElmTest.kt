package com.fuelwise.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ElmTest {
    @Test fun parsesStandardReplies() {
        assertEquals(60.0, Elm.value(0x0D, Elm.payload("410D3C\r\r", "010D")!!)!!, 0.01)
        assertEquals(1726.0, Elm.value(0x0C, Elm.payload("SEARCHING...\r41 0C 1A F8\r", "010C")!!)!!, 0.01)
        assertEquals(40.0, Elm.value(0x2F, Elm.payload("412F66", "012F")!!)!!, 0.2)
        assertEquals(12.5, Elm.value(0x5E, Elm.payload("415E00FA", "015E")!!)!!, 0.01)
        assertEquals(287468.0, Elm.value(0xA6, Elm.payload("41A6002BDD38", "01A6")!!)!!, 0.01)
        assertNull(Elm.payload("NO DATA", "012F"))
        assertNull(Elm.payload("CAN ERROR", "010D"))
    }

    @Test fun supportedBitmap() {
        // BE 3E B8 11: classic example from the OBD2 spec
        val s = Elm.supported(Elm.payload("4100BE3EB811", "0100")!!, 0)
        assertTrue(0x01 in s && 0x0C in s && 0x0D in s && 0x20 in s)
        assertTrue(0x02 !in s)
    }

    @Test fun customRequestAndFormula() {
        val d = Elm.payload("61295A00", "2129")!!
        assertEquals(45.0, Elm.formula("A*0.5", d)!!, 0.001)
        assertEquals(90.0 * 256 / 10, Elm.formula("(A*256+B)/10", d)!!, 0.001)
        assertNull(Elm.formula("A*", d))
    }

    @Test fun petrolMaf() { assertEquals(3.29, Elm.petrolRateFromMaf(10.0), 0.01) }
}
