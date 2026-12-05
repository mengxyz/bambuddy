import { fireEvent, screen } from '@testing-library/react';
import { useState } from 'react';
import { describe, expect, it } from 'vitest';
import { PrintOptionsPanel } from '../../components/PrintModal/PrintOptions';
import { DEFAULT_PRINT_OPTIONS } from '../../components/PrintModal/types';
import { render } from '../utils';

function Options({ allowed }: { allowed: boolean }) {
  const [options, setOptions] = useState(DEFAULT_PRINT_OPTIONS);
  return <PrintOptionsPanel options={options} onChange={setOptions} defaultExpanded canConfigureSpeed={allowed} />;
}

describe('automatic queue print speed', () => {
  it('defaults to off and sets a speed and optional layer', () => {
    render(<Options allowed />);
    const toggle = screen.getByRole('checkbox', { name: 'Automatic print speed' });
    expect(toggle).not.toBeChecked();
    fireEvent.click(toggle);
    const speed = screen.getByRole('combobox', { name: 'Print Speed' });
    const layer = screen.getByRole('spinbutton', { name: 'After layer' });
    expect(speed).toHaveValue('2');
    expect(layer).toHaveValue(null);
    fireEvent.change(speed, { target: { value: '4' } });
    fireEvent.change(layer, { target: { value: '1' } });
    expect(speed).toHaveValue('4');
    expect(layer).toHaveValue(1);
    fireEvent.click(toggle);
    expect(screen.queryByRole('spinbutton', { name: 'After layer' })).toBeNull();
  });

  it('hides the setting without printer control permission', () => {
    render(<Options allowed={false} />);
    expect(screen.queryByRole('checkbox', { name: 'Automatic print speed' })).toBeNull();
  });
});
