import { fireEvent, render, screen } from '@testing-library/react';
import { FileQuestion } from 'lucide-react';
import { describe, expect, it, vi } from 'vitest';
import { EmptyState } from '../components/ui/EmptyState';
import { Modal } from '../components/ui/Modal';

describe('UI components', () => {
  it('renders EmptyState title, description, and optional action button', () => {
    const onRetry = vi.fn();
    render(
      <EmptyState
        icon={FileQuestion}
        title="No matching documents"
        description="Try broadening your filters or retry the search."
        action={
          <button type="button" onClick={onRetry}>
            Retry search
          </button>
        }
      />,
    );

    expect(screen.getByText('No matching documents')).toBeInTheDocument();
    expect(screen.getByText('Try broadening your filters or retry the search.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry search' }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it('handles Modal visibility, Escape key, and close button safely', () => {
    const onClose = vi.fn();
    const { rerender } = render(
      <Modal open={false} onClose={onClose} title="Delete document">
        <p>Hidden body</p>
      </Modal>,
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    rerender(
      <Modal open onClose={onClose} title="Delete document" description="Action cannot be undone">
        <p>Confirm removal</p>
      </Modal>,
    );
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.getByText('Confirm removal')).toBeInTheDocument();

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'Close dialog' }));
    expect(onClose).toHaveBeenCalledTimes(2);
  });
});
