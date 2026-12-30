"""Windows Qt 隐藏渲染、采集联动、审批与本地导出回归。"""
from pathlib import Path
import sys
import time
import unittest
import tempfile
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'app'))
from window import QApplication,Window,STYLE,Qt
from backend import RAM


def _pump(seconds=.28):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        QApplication.processEvents()
        time.sleep(.01)


class Desktop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])
        cls.app.setStyle('Fusion')
        cls.app.setStyleSheet(STYLE)

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.home=Path(self.tmp.name)
        mock=patch('core.probes',return_value=[])
        mock.start()
        self.addCleanup(mock.stop)
        self._open()
        self.w.connect_device()
        _pump()

    def _open(self):
        w=self.w=Window(self.home)
        w.setAttribute(Qt.WA_DontShowOnScreen)
        w.show()
        _pump()

    def tearDown(self):
        self.w.draft.clear()
        self.w.close()
        self.tmp.cleanup()

    def test_layout(self):
        w=self.w
        w.split.setSizes([315,1000])
        w.vsplit.setSizes([540,242])
        _pump()
        sizes=w.split.sizes(),w.vsplit.sizes()
        w.left_action.setChecked(False)
        w.log_action.setChecked(False)
        _pump()
        self.assertTrue(w.back_log.isVisible() and w.back_left.isVisible())
        w.back_left.click()
        w.back_log.click()
        _pump()
        self.assertTrue(w.left.isVisible() and w.logs.isVisible())
        self.assertLess(abs(w.split.sizes()[0]-sizes[0][0]),12)
        self.assertLess(abs(w.vsplit.sizes()[1]-sizes[1][1]),12)
        w.log_action.setChecked(False)
        w.close()
        self._open()
        self.assertTrue(self.w.back_log.isVisible())
        self.assertFalse(self.w.core.device)

    def test_views(self):
        w=self.w
        w.open_page(2)
        w._demo()
        w._start()
        _pump(.5)
        job=w.core.jobs[w.task.currentData()]
        self.assertTrue(w.cached)
        count=job['count']
        for i in [1,0,2,2,3]:
            w.open_page(i)
        self.assertEqual(w.tabs.count(),4)
        w._close_page(w.tabs.indexOf(w.pages[2]))
        w.log_action.setChecked(False)
        _pump(.4)
        w.open_page(2)
        self.assertEqual(w.task.currentData(),job['id'])
        self.assertGreater(job['count'],count)
        w._stop()
        _pump()
        self.assertEqual(job['state'],'stopped')
        w._cursors()
        self.assertIn('Δt',w.measure.text())
        path=self.home/'rows.csv'
        with patch('widgets.QFileDialog.getSaveFileName',return_value=(str(path),'csv')):
            w._export_data()
        self.assertEqual(len(path.read_text(encoding='utf-8-sig').splitlines())-1,sum(map(len,w.cached)))
        w.log_action.setChecked(True)
        _pump()
        self.assertTrue(w.log_rows)

    def test_memory(self):
        w=self.w
        w.open_page(1)
        w.core.device.mem[0:4]=bytes.fromhex('01020304')
        w.addr.setText(hex(RAM))
        w.length.setText('4')
        for width in (8,16,32):
            w.width.setCurrentText(str(width))
            w._memory()
            _pump()
            self.assertEqual(len(w.memory),32//width)
        self.assertEqual(w.memory[0]['display'],'0x04030201')
        w.byteorder.setCurrentText('big')
        self.assertEqual(w.memory[0]['display'],'0x01020304')
        path=self.home/'memory.bin'
        with patch('widgets.QFileDialog.getSaveFileName',return_value=(str(path),'bin')):
            w._save_mem(True)
        self.assertEqual(path.read_bytes(),bytes.fromhex('01020304'))

    def test_linked_approval(self):
        w=self.w
        w.core.clients.add('sdk')
        for allow in (False,True):
            req=w.core.call('memory_write',dict(session=w.core.session,address=RAM,values=[19]),'sdk')
            _pump()
            dialog=w.dialogs[req['request']]
            dialog.accept() if allow else dialog.reject()
            _pump()
            self.assertEqual(w.core.device.read(RAM,32),19 if allow else 0)
        w.core.clients.discard('sdk')

    def test_edit(self):
        w=self.w
        w.tree.setCurrentItem(w.reg_nodes['DEMO.CTRL'])
        self.assertFalse(w.bit_buttons[1].isEnabled())
        self.assertFalse(w.fields.cellWidget(0,4).isEnabled())
        w._single()
        _pump()
        self.assertTrue(w.bit_buttons[1].isEnabled())
        self.assertFalse(w.bit_buttons[3].isEnabled())
        w._flip(1)
        self.assertEqual(w.draft['DEMO.CTRL'],6)
        w._cancel_edit()
        c=w.fields.cellWidget(0,4)
        c.setCurrentIndex(c.findData(2))
        w._enum(c,w.core.regs['DEMO.CTRL']['fields']['MODE'])
        self.assertEqual(w.draft['DEMO.CTRL'],6)
        w._preview('0x6')
        w._apply()
        _pump()
        self.assertEqual(len(w.dialogs),1)
        next(iter(w.dialogs.values())).accept()
        _pump()
        self.assertEqual(w.core.device.regs[0x40000000],6)
        self.assertEqual(w._current(),6)
        self.assertFalse(w.draft)


if __name__=='__main__':
    unittest.main()
