'''
Text shown by the Thevenin calibration wizard (``wizard.enaml``).

Kept out of the .enaml file because Enaml keeps backslash escapes in
f-strings literally (``\\n`` shows as a backslash and n). Functions take the
values the text depends on as arguments, so that a ``<<`` binding in the
wizard, which updates only on the attributes it reads itself, updates when
they change.
'''
from cftscal import thevenin as th

from .session import MIN_TUBES


INTRODUCTION = (
    'For each tube:\n\n'
    '1. Insert the probe into the tube until it seals, then click Record.\n'
    '2. psi opens with the stimulus already set. Click Start, wait until it '
    'finishes, then close psi. Do not change the stimulus settings.\n'
    '3. Remove the probe, insert it again, and record a second time. The two '
    'recordings must agree; if they do not, record again.\n\n'
    'After the last tube, the source is fitted and checked. Accept it to '
    'save it.\n\n'
    'Before starting, check that the probe tip is clean and the probe tube '
    'is not blocked.'
)


def session_summary(session):
    '''
    What is being calibrated, and where it is saved.
    '''
    return (f'Starship {session.starship} on {session.connection_label}, '
            f'{session.output} output, {session.gain:g} dB gain\n'
            f'{session.tube_set.label} ({len(session.tubes)} tubes), '
            f'{session.temperature:g} °C\n'
            f'Saved in {session.path}')


def heading(text):
    '''
    A page heading. Written as HTML, which Qt renders: Enaml's ``font =
    'bold ...'`` gives Qt 6 a weight on Qt 5's scale (75), which it draws
    nearly thin.
    '''
    return f'<span style="font-size: 12pt; font-weight: 600;">{text}</span>'


def tube_heading(index, n, tube):
    return heading(f'Tube {index + 1} of {n}: {tube.coupler}')


def tube_instructions(tube):
    return (f'Insert the probe into {tube.coupler} ({tube.length_mm:.1f} mm '
            f'long, {tube.design_frequency / 1e3:g} kHz) until it seals, and '
            'click Record. Record it twice, removing and reinserting the probe '
            'in between.')


def rejected_text(rejected):
    '''
    The recordings of a tube that were not used (`TubeRecording.rejected`),
    and why.
    '''
    if not rejected:
        return ''
    lines = [f'{path.name}: {reason}' for path, reason in rejected]
    return 'Not used:\n' + '\n'.join(lines)


def check_rows(checks):
    '''
    One line per tube for the fit page, from `cftscal.thevenin.tube_checks`.
    '''
    if checks is None:
        return []
    rows = []
    for _, row in checks.iterrows():
        text = (f'{row["coupler"]}: fitted length {row["fitted_length"] * 1e3:.2f} mm '
                f'({row["length_ratio"]:.0%} of nominal), '
                f'leave-one-out error {row["leave_one_out_error"]:.0%}')
        if row['problem']:
            text = text + '. ' + row['problem']
        rows.append(text)
    return rows


def fit_summary(session, source, checks, fit_error):
    '''
    The result of the fit: `session`'s `source`, `checks` and `fit_error`.
    '''
    if source is None or checks is None:
        n = len(session.tubes_to_fit())
        if n < MIN_TUBES:
            return (f'Only {n} tubes are done. At least {MIN_TUBES} are '
                    'needed: go back and record more.')
        if fit_error:
            return 'The fit failed: ' + fit_error
        return ''
    a = source.accuracy(th.CHECK_BAND)
    problems = int((checks['problem'] != '').sum())
    text = (f'Fitted from {len(source.tubes)} tubes. From '
            f'{th.CHECK_BAND[0] / 1e3:g} to {th.CHECK_BAND[1] / 1e3:g} kHz: '
            f'median residual {a["median_fit_residual"]:.1e} '
            f'({a["median_residual_over_noise_floor"]:.0f} times the noise '
            f'floor), {a["fraction_reliable"]:.0%} of frequencies reliable.')
    if problems:
        text = text + f' {problems} tube(s) need attention (below).'
    else:
        text = text + ' No problems found.'
    return text


def tubes_with_problems(tubes, checks):
    '''
    The tubes (`TubeRecording`) the checks found a problem with.
    '''
    if checks is None:
        return []
    couplers = set(checks.loc[checks['problem'] != '', 'coupler'])
    return [t for t in tubes if t.coupler in couplers]
