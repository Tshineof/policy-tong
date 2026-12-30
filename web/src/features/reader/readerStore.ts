import { create } from 'zustand';

export interface SelectedEvidenceRef {
  answerId: string;
  revisionId: string;
  evidenceId: string;
  label: string;
}

interface ReaderState {
  selected: SelectedEvidenceRef | null;
  desktopOpen: boolean;
  drawerOpen: boolean;
  manuallyClosedAnswerId: string | null;
  selectionSeq: number;
  selectEvidence: (ref: SelectedEvidenceRef, opts?: { openDrawer?: boolean }) => void;
  autoOpenForAnswer: (ref: SelectedEvidenceRef, isNarrow: boolean) => void;
  closeDesktop: () => void;
  setDrawerOpen: (open: boolean) => void;
  clearSelection: () => void;
  invalidateIfRemoved: (answerId: string, validEvidenceIds: Set<string>) => void;
}

export const useReaderStore = create<ReaderState>((set, get) => ({
  selected: null,
  desktopOpen: false,
  drawerOpen: false,
  manuallyClosedAnswerId: null,
  selectionSeq: 0,

  selectEvidence: (ref, opts) =>
    set((state) => ({
      selected: ref,
      desktopOpen: true,
      drawerOpen: opts?.openDrawer ? true : state.drawerOpen,
      manuallyClosedAnswerId: null,
      selectionSeq: state.selectionSeq + 1,
    })),

  autoOpenForAnswer: (ref, isNarrow) => {
    const state = get();
    // Respect manual close for the same answerId (Section 8)
    if (state.manuallyClosedAnswerId === ref.answerId) {
      return;
    }
    if (isNarrow) {
      // Narrow screen (< 1060px): do not auto-pop drawer; only record selection if user clicks
      return;
    }
    set({
      selected: ref,
      desktopOpen: true,
      selectionSeq: state.selectionSeq + 1,
    });
  },

  closeDesktop: () =>
    set((state) => ({
      desktopOpen: false,
      manuallyClosedAnswerId: state.selected?.answerId ?? state.manuallyClosedAnswerId,
    })),

  setDrawerOpen: (open) => set({ drawerOpen: open }),

  clearSelection: () =>
    set((state) => ({
      selected: null,
      desktopOpen: false,
      drawerOpen: false,
      manuallyClosedAnswerId: null,
      selectionSeq: state.selectionSeq + 1,
    })),

  invalidateIfRemoved: (answerId, validEvidenceIds) => {
    const state = get();
    if (
      state.selected &&
      state.selected.answerId === answerId &&
      !validEvidenceIds.has(state.selected.evidenceId)
    ) {
      set({
        selected: null,
        desktopOpen: false,
        drawerOpen: false,
        selectionSeq: state.selectionSeq + 1,
      });
    }
  },
}));
