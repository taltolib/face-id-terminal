import React, { createContext, useContext, useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api } from '../api/client';

export interface Branch {
  name: string;
  prefix: string;
}

interface BranchContextType {
  branches: Branch[];
  /** '' — barcha filiallar */
  branch: string;
  setBranch: (b: string) => void;
  /** API so'roviga qo'shiladigan parametr: "&branch=..." yoki "" */
  branchParam: string;
}

const BranchContext = createContext<BranchContextType | undefined>(undefined);
const KEY = 'davomat_branch';

export const BranchProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [branch, setBranchState] = useState<string>(() => {
    try {
      return localStorage.getItem(KEY) || '';
    } catch {
      return '';
    }
  });

  const { data: branches = [] } = useQuery<Branch[]>({
    queryKey: ['branches'],
    queryFn: async () => (await api.get('/branches')).data,
    staleTime: Infinity,
  });

  // Saqlangan filial endi mavjud bo'lmasa — barchasiga qaytamiz;
  // faqat bitta filial biriktirilgan admin darhol o'z filialida ochiladi
  useEffect(() => {
    if (branches.length === 1 && branch !== branches[0].name) setBranchState(branches[0].name);
    else if (branch && branches.length && !branches.some((b) => b.name === branch)) setBranchState('');
  }, [branches, branch]);

  const setBranch = (b: string) => {
    setBranchState(b);
    try {
      localStorage.setItem(KEY, b);
    } catch {
      /* private rejim */
    }
  };

  const branchParam = branch ? `&branch=${encodeURIComponent(branch)}` : '';

  return (
    <BranchContext.Provider value={{ branches, branch, setBranch, branchParam }}>
      {children}
    </BranchContext.Provider>
  );
};

export const useBranch = () => {
  const ctx = useContext(BranchContext);
  if (!ctx) throw new Error('useBranch must be used within BranchProvider');
  return ctx;
};

/** Mahalliy (Toshkent) sana YYYY-MM-DD — toISOString() UTC bo'lgani uchun tunda kechagi kunni beradi */
export const localDate = (d: Date = new Date()) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
