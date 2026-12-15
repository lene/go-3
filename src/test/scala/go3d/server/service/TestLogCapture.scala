package go3d.server.service

import org.junit.jupiter.api.{Assertions, Test}
import org.slf4j.LoggerFactory

import java.util.concurrent.atomic.AtomicBoolean

class TestLogCapture:

  /** Another suite logs through the same logger while a test captures it, as the access logger
    * does: the capture must neither race with that thread's appends nor miss its own line. It logs
    * at error level, which TestServer's quieter root logger still lets through.
    */
  @Test def testCaptureWhileAnotherThreadLogs(): Unit =
    // waits for SLF4J to finish initialising, whose substitute loggers only replay later
    val _ = LogCapture.errorsDuring(getClass)(())
    val logger = LoggerFactory.getLogger(getClass)
    val running = AtomicBoolean(true)
    val other = Thread(() => while running.get() do logger.error("other"))
    other.start()
    try
      (1 to 2000).foreach { i =>
        val (_, messages) = LogCapture.errorsDuring(getClass)(logger.error(s"own $i"))
        Assertions.assertTrue(messages.contains(s"own $i"), messages.take(5).toString)
      }
    finally
      running.set(false)
      other.join()
