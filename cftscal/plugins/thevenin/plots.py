'''
Plots for the Thevenin Calibration workspace: one tube's recordings, a fitted
source, and the sources in the list of calibrations.
'''
from atom.api import Atom, Typed, Value
import numpy as np
import pyqtgraph as pg

from psiaudio import util

from cftscal import thevenin as th
from ..widgets import SinglePlotManager


#: Colors for curves, in order.
COLORS = [
    (31, 119, 180), (255, 127, 14), (44, 160, 44), (214, 39, 40),
    (148, 103, 189), (140, 86, 75), (227, 119, 194), (127, 127, 127),
]

#: Frequencies (Hz) shown.
FREQ_RANGE = (th.STIMULUS['hw_ao_chirp_start_frequency'],
              th.STIMULUS['hw_ao_chirp_end_frequency'])


def color(i):
    return COLORS[i % len(COLORS)]


#: Frequency ticks (Hz).
FREQ_TICKS = [250, 500, 1e3, 2e3, 4e3, 8e3, 16e3, 32e3]


#: Legend positions (pyqtgraph offsets: positive from the left or top,
#: negative from the right or bottom).
TOP_LEFT = (10, 10)
BOTTOM_LEFT = (10, -10)


def make_plot(title, y_label, y_units=None, log_y=False, legend=TOP_LEFT,
              legend_columns=1):
    '''
    A plot against frequency (log axis, ticks in kHz), white background.

    `legend` is the legend's position (None for no legend). It has a
    background so it can be read over curves.
    '''
    plot = pg.PlotItem(title=title)
    plot.getViewBox().setBackgroundColor('w')
    plot.setLogMode(x=True, y=log_y)
    plot.showGrid(x=True, y=True, alpha=0.3)
    # Fixed ticks: pyqtgraph's automatic SI prefixes on a log axis give
    # ticks such as "2·10¹".
    bottom = plot.getAxis('bottom')
    bottom.setLabel('Frequency (kHz)')
    bottom.setTicks([[(np.log10(f), f'{f / 1e3:g}') for f in FREQ_TICKS]])
    left = plot.getAxis('left')
    left.enableAutoSIPrefix(False)
    left.setLabel(y_label if y_units is None else f'{y_label} ({y_units})')
    plot.setXRange(np.log10(FREQ_RANGE[0]), np.log10(FREQ_RANGE[1]), padding=0)
    if legend is not None:
        plot.addLegend(offset=legend, brush=(255, 255, 255, 200),
                       pen=(200, 200, 200), colCount=legend_columns)
    return plot


def _band(freq, *arrays):
    m = (freq >= FREQ_RANGE[0]) & (freq <= FREQ_RANGE[1])
    return [freq[m]] + [a[m] for a in arrays]


def _shade_check_band(plot):
    region = pg.LinearRegionItem(np.log10(th.CHECK_BAND), movable=False,
                                 brush=(0, 0, 255, 20), pen=pg.mkPen(None))
    region.setZValue(-10)
    plot.addItem(region)


class TubePlot(Atom):
    '''
    Every recording of one tube: level (solid) and noise floor (dotted).
    Redrawn when a recording is added.
    '''

    tube = Value()
    component = Typed(pg.GraphicsLayout)
    plot = Value()

    def __init__(self, tube):
        super().__init__(tube=tube)
        self.component = pg.GraphicsLayout()
        self.plot = make_plot(f'{tube.coupler} recordings', 'Level',
                              'dB re 1 Vrms', legend=BOTTOM_LEFT)
        _shade_check_band(self.plot)
        self.component.addItem(self.plot)
        tube.observe('responses', self.redraw)
        self.redraw()

    def redraw(self, event=None):
        plot = self.plot
        for item in list(plot.listDataItems()):
            plot.removeItem(item)
        if plot.legend is not None:
            plot.legend.clear()
        for i, r in enumerate(self.tube.responses):
            f, P, noise = _band(r.P.index.values, np.abs(r.P.values), r.noise.values)
            pen = pg.mkPen(color(i), width=2)
            plot.plot(f, util.db(P), pen=pen, name=f'Recording {i + 1}')
            pen = pg.mkPen(color(i), width=1, style=pg.QtCore.Qt.PenStyle.DotLine)
            plot.plot(f, util.db(noise), pen=pen)


class FitPlots(Atom):
    '''
    A fitted source: the tubes and Ps, Zs, the fit residual against the
    residual expected from noise, and each tube's impedance predicted from
    the others.
    '''

    component = Typed(pg.GraphicsLayout)
    plots = Value()

    def __init__(self):
        super().__init__()
        self.component = pg.GraphicsLayout()
        self.plots = {
            'tubes': make_plot('Tubes (color) and source pressure Ps (black)',
                               'Level', 'dB re 1 Vrms', legend=BOTTOM_LEFT,
                               legend_columns=2),
            'Zs': make_plot('Source impedance |Zs|', '|Zs|', 'dB re ρc/S',
                            legend=None),
            'error': make_plot('Fit residual (black) and noise floor (gray)',
                               'Residual', log_y=True),
            'loo': make_plot('Each tube from the others (solid) and model (dotted)',
                             '|Z|', 'dB re ρc/S', legend_columns=2),
        }
        self.component.addItem(self.plots['tubes'], 0, 0)
        self.component.addItem(self.plots['Zs'], 0, 1)
        self.component.addItem(self.plots['error'], 1, 0)
        self.component.addItem(self.plots['loo'], 1, 1)
        for plot in self.plots.values():
            _shade_check_band(plot)

    def clear(self):
        for plot in self.plots.values():
            for item in list(plot.listDataItems()):
                plot.removeItem(item)
            if plot.legend is not None:
                plot.legend.clear()

    def update(self, source):
        '''
        Show `source` (`cftscal.thevenin.TheveninSource`), or nothing if None.
        '''
        self.clear()
        if source is None:
            return
        freq = source.freq
        black = pg.mkPen('k', width=2)
        gray = pg.mkPen((150, 150, 150), width=1)
        dotted = pg.QtCore.Qt.PenStyle.DotLine

        plot = self.plots['tubes']
        for i, (F, r) in enumerate(source.tubes):
            f, P = _band(r.P.index.values, np.abs(r.P.values))
            plot.plot(f, util.db(P), pen=pg.mkPen(color(i), width=1),
                      name=r.coupler)
        plot.plot(freq, util.db(np.abs(source.Ps)), pen=black, name='Ps')

        self.plots['Zs'].plot(freq, util.db(np.abs(source.Zs)), pen=black)

        plot = self.plots['error']
        plot.plot(freq, source.noise_floor, pen=gray, name='Noise floor')
        plot.plot(freq, source.error, pen=black, name='Residual')

        plot = self.plots['loo']
        predicted, model = source.leave_one_out()
        for i, (F, r) in enumerate(source.tubes):
            plot.plot(freq, util.db(np.abs(predicted[i])),
                      pen=pg.mkPen(color(i), width=1), name=r.coupler)
            plot.plot(freq, util.db(np.abs(model[i])),
                      pen=pg.mkPen(color(i), width=1, style=dotted))
        plot.setYRange(-40, 40)


class TheveninPlotManager(SinglePlotManager):
    '''
    One quantity of the selected sources in the list of calibrations.
    Subclasses set the labels and `values`.
    '''

    x_units = 'Hz'

    def values(self, source):
        raise NotImplementedError

    def _plot(self, calibration, plot):
        source = calibration.load()
        m = source.freq > 0
        plot.setData(np.log10(source.freq[m]), self.values(source)[m])


class SourcePressurePlotManager(TheveninPlotManager):

    y_label = 'Source pressure Ps'
    y_units = 'dB SPL at 1 Vrms'

    def values(self, source):
        return util.db(np.abs(source.Ps_per_volt), 20e-6)


class SourceImpedancePlotManager(TheveninPlotManager):

    y_label = 'Source impedance |Zs|'
    y_units = 'dB re 1 MPa·s/m³'

    def values(self, source):
        return util.db(np.abs(source.Zs_acoustic), 1e6)


class FitErrorPlotManager(TheveninPlotManager):

    y_label = 'Fit residual'
    y_units = 'dB'

    def values(self, source):
        return 10 * np.log10(source.error)
