package go3d.server.service

import ch.qos.logback.classic.{Level, LoggerContext}
import ch.qos.logback.classic.spi.ILoggingEvent
import ch.qos.logback.core.UnsynchronizedAppenderBase
import org.junit.jupiter.api.Assertions
import org.slf4j.LoggerFactory

import java.util.concurrent.{ConcurrentLinkedQueue, CopyOnWriteArrayList}
import scala.annotation.tailrec
import scala.jdk.CollectionConverters.*

/** Captures the log of a class, to check that a failure is logged. */
object LogCapture:
  /** The result of `action` and the messages that the logger of `loggerClass` logged at error
    * level while it ran. Other suites can log through the same logger meanwhile, so a caller looks
    * for its own message instead of counting them.
    */
  def errorsDuring[T](loggerClass: Class[?])(action: => T): (T, List[String]) =
    messagesDuring(loggerClass.getName, Level.ERROR)(action)

  /** The result of `action` and the messages that the logger `loggerName` logged at `level` while
    * it ran; as in [[errorsDuring]], a caller looks for its own message.
    */
  def messagesDuring[T](loggerName: String, level: Level)(action: => T): (T, List[String]) =
    awaitLogback(attemptsLeft = 500)
    val events = ConcurrentLinkedQueue[ILoggingEvent]()
    val listener: ILoggingEvent => Unit = event =>
      if event.getLoggerName == loggerName && event.getLevel == level then events.add(event)
    listeners.add(listener)
    val result =
      try action
      finally
        val _ = listeners.remove(listener)
    (result, events.asScala.toList.map(_.getFormattedMessage))

  /** The captures running now. Logback cannot attach an appender for each capture: when another
    * thread logs through the same logger at that moment, its cached appender array can miss the new
    * one until the next change. So logback-test.xml attaches one [[CapturingAppender]] for good.
    */
  private val listeners = CopyOnWriteArrayList[ILoggingEvent => Unit]()

  private[service] def publish(event: ILoggingEvent): Unit = listeners.forEach(_(event))

  /** Waits until SLF4J hands out logback's loggers. While it is still initialising, which a suite
    * running in parallel can be doing, it queues the events and replays them later, after the
    * capture (this failed a test in #183); waits for at most 5 seconds.
    */
  @tailrec
  private def awaitLogback(attemptsLeft: Int): Unit =
    LoggerFactory.getILoggerFactory match
      case _: LoggerContext => ()
      case _ if attemptsLeft > 0 =>
        Thread.sleep(10)
        awaitLogback(attemptsLeft - 1)
      case other => Assertions.fail(s"not logback's logger factory: $other")

/** Hands every event to the running captures of [[LogCapture]]; attached in logback-test.xml. */
class CapturingAppender extends UnsynchronizedAppenderBase[ILoggingEvent]:
  override def append(event: ILoggingEvent): Unit = LogCapture.publish(event)
