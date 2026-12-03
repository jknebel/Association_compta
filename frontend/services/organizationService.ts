import { collection, collectionGroup, doc, setDoc, getDoc, updateDoc, deleteDoc, deleteField, getDocs, query, where, writeBatch, runTransaction } from 'firebase/firestore';
import { getFirestore } from 'firebase/firestore';
import { app } from './dataService';
import { Organization, Comptabilite, CustomField, Invitation, OrgRole, ComptaRole, OrganizationMember } from '../types/rbac';
import { Account, AccountType, Transaction, TransactionStatus, Receipt } from '../../types';
import { performReceiptTransfer, type TransferActor, type TransferTxAdapter } from './receiptTransfer';
import { generateSecureInviteCode, generateSecureHexToken } from './cryptoRandom.ts';

export const getDb = () => {
    if (!app) throw new Error("Firebase app not initialized");
    return getFirestore(app);
}

export const createOrganization = async (
    name: string, 
    description: string, 
    adminUid: string, 
    adminEmail?: string
): Promise<string> => {
    const db = getDb();
    const orgRef = doc(collection(db, 'organizations'));
    const orgId = orgRef.id;

    const normalizedAdminEmail = adminEmail ? adminEmail.trim().toLowerCase() : undefined;

    const newOrg: Organization = {
        id: orgId,
        name,
        description,
        createdAt: Date.now(),
        createdBy: adminUid,
        adminEmail: normalizedAdminEmail,
        customFields: []
    };

    const initialInviteCode = generateSecureInviteCode();
    await setDoc(orgRef, newOrg);
    await setDoc(doc(db, 'organizations', orgId, 'private', 'invite'), {
        inviteCode: initialInviteCode,
        updatedAt: Date.now()
    });
    await setDoc(doc(db, 'inviteCodes', initialInviteCode), {
        orgId,
        orgName: name,
        createdAt: Date.now()
    });
    
    // Add Super Admin creator to members
    const creatorMemberRef = doc(db, 'organizations', orgId, 'members', adminUid);
    await setDoc(creatorMemberRef, {
        role: OrgRole.ADMIN,
        status: 'approved',
        joinedAt: Date.now(),
        uid: adminUid
    });

    // If an admin email was specified and differs from creator, also link them as ADMIN
    if (normalizedAdminEmail) {
        const usersSnap = await getDocs(query(collection(db, 'users'), where('email', '==', normalizedAdminEmail)));
        const targetDocId = !usersSnap.empty ? usersSnap.docs[0].id : normalizedAdminEmail;
        const targetUid = !usersSnap.empty ? usersSnap.docs[0].id : undefined;

        const orgAdminMemberRef = doc(db, 'organizations', orgId, 'members', targetDocId);
        await setDoc(orgAdminMemberRef, {
            role: OrgRole.ADMIN,
            status: 'approved',
            joinedAt: Date.now(),
            email: normalizedAdminEmail,
            uid: targetUid || null
        }, { merge: true });
    }

    return orgId;
};

export const deleteOrganization = async (orgId: string): Promise<void> => {
    const db = getDb();
    await deleteDoc(doc(db, 'organizations', orgId));
};

export const getOrganization = async (orgId: string): Promise<Organization | null> => {
    const db = getDb();
    const docSnap = await getDoc(doc(db, 'organizations', orgId));
    if (docSnap.exists()) {
        return { ...(docSnap.data() as Organization), id: docSnap.id };
    }
    return null;
}

export const updateOrganization = async (orgId: string, data: Partial<Organization>): Promise<void> => {
    const db = getDb();
    await updateDoc(doc(db, 'organizations', orgId), data);
}

export const changeOrganizationAdmin = async (orgId: string, newAdminEmail: string): Promise<void> => {
    const db = getDb();
    const normalized = newAdminEmail.trim().toLowerCase();

    // 1. Update org document
    await updateDoc(doc(db, 'organizations', orgId), {
        adminEmail: normalized
    });

    // 2. Link member as ADMIN in organization members
    const usersSnap = await getDocs(query(collection(db, 'users'), where('email', '==', normalized)));
    const targetDocId = !usersSnap.empty ? usersSnap.docs[0].id : normalized;
    const targetUid = !usersSnap.empty ? usersSnap.docs[0].id : undefined;

    const orgAdminMemberRef = doc(db, 'organizations', orgId, 'members', targetDocId);
    await setDoc(orgAdminMemberRef, {
        role: OrgRole.ADMIN,
        status: 'approved',
        joinedAt: Date.now(),
        email: normalized,
        uid: targetUid || null
    }, { merge: true });
};

export const createComptabilite = async (orgId: string, data: Omit<Comptabilite, 'id' | 'createdAt'>, creatorUid: string): Promise<string> => {
    const db = getDb();
    const comptaRef = doc(collection(db, 'organizations', orgId, 'comptabilites'));
    
    const newCompta: Comptabilite = {
        ...data,
        createdBy: data.createdBy || creatorUid,
        id: comptaRef.id,
        createdAt: Date.now()
    };

    await setDoc(comptaRef, newCompta);

    // Add the creator as COMPTABLE
    const memberRef = doc(db, 'organizations', orgId, 'comptabilites', comptaRef.id, 'members', creatorUid);
    await setDoc(memberRef, {
        role: ComptaRole.COMPTABLE,
        uid: creatorUid,
        joinedAt: Date.now()
    });

    // Also update org member record if it exists
    try {
        const orgMemberRef = doc(db, 'organizations', orgId, 'members', creatorUid);
        const orgMemberSnap = await getDoc(orgMemberRef);
        if (orgMemberSnap.exists()) {
            await updateDoc(orgMemberRef, {
                [`comptaAccess.${comptaRef.id}`]: ComptaRole.COMPTABLE
            });
        }
    } catch (e) {
        console.warn("Could not update member comptaAccess:", e);
    }

    return comptaRef.id;
}

export const renameComptabilite = async (
    orgId: string,
    comptaId: string,
    newName: string,
    newDescription?: string,
    fiscalYears?: {
        startYear?: number | null;
        endYear?: number | null;
        existingStart?: string;
        existingEnd?: string;
    }
): Promise<{ fiscalPeriod?: string; fiscalYearStart?: string; fiscalYearEnd?: string }> => {
    const db = getDb();
    const updates: Record<string, any> = { name: newName.trim() };
    if (newDescription !== undefined) {
        updates.description = newDescription.trim();
    }

    const result: { fiscalPeriod?: string; fiscalYearStart?: string; fiscalYearEnd?: string } = {};
    if (fiscalYears && fiscalYears.startYear && fiscalYears.endYear) {
        const sYear = Number(fiscalYears.startYear);
        const eYear = Number(fiscalYears.endYear);
        const period = `${sYear}-${eYear}`;
        updates.fiscalPeriod = period;
        result.fiscalPeriod = period;

        const existingStartMatch = (fiscalYears.existingStart || '').match(/^\d{4}-(\d{2}-\d{2})$/);
        const existingEndMatch = (fiscalYears.existingEnd || '').match(/^\d{4}-(\d{2}-\d{2})$/);
        const defaultStartMD = eYear > sYear ? '10-01' : '01-01';
        const defaultEndMD = eYear > sYear ? '09-30' : '12-31';

        const nextStart = `${sYear}-${existingStartMatch ? existingStartMatch[1] : defaultStartMD}`;
        const nextEnd = `${eYear}-${existingEndMatch ? existingEndMatch[1] : defaultEndMD}`;
        updates.fiscalYearStart = nextStart;
        updates.fiscalYearEnd = nextEnd;
        result.fiscalYearStart = nextStart;
        result.fiscalYearEnd = nextEnd;
    }

    await updateDoc(doc(db, 'organizations', orgId, 'comptabilites', comptaId), updates);
    return result;
};

export const normalizeDateToYMD = (raw?: string | number | null): string | null => {
    if (raw === undefined || raw === null || raw === '') return null;
    if (typeof raw === 'number' && Number.isFinite(raw)) {
        const d = new Date(raw);
        if (!isNaN(d.getTime())) return d.toISOString().split('T')[0];
        return null;
    }
    const str = String(raw).trim();
    if (!str) return null;

    // YYYY-MM-DD (or ISO timestamp starting with YYYY-MM-DD)
    const isoMatch = str.match(/^(\d{4})-(\d{2})-(\d{2})/);
    if (isoMatch) {
        return `${isoMatch[1]}-${isoMatch[2]}-${isoMatch[3]}`;
    }

    // DD.MM.YYYY or DD/MM/YYYY or DD.MM.YY or DD/MM/YY
    const euMatch = str.match(/^(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})$/);
    if (euMatch) {
        const day = euMatch[1].padStart(2, '0');
        const month = euMatch[2].padStart(2, '0');
        let year = euMatch[3];
        if (year.length === 2) {
            year = `20${year}`;
        }
        return `${year}-${month}-${day}`;
    }

    return null;
};

export const addDaysToYMD = (ymd: string, days: number): string => {
    const match = ymd.match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!match) return ymd;
    const d = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
    d.setUTCDate(d.getUTCDate() + days);
    return d.toISOString().split('T')[0];
};

export const getLastTransactionDateYMD = (transactions: Array<{ date?: string; status?: string }>): string | null => {
    let latest: string | null = null;
    for (const t of transactions) {
        if (t.status === TransactionStatus.ARCHIVED) continue;
        const ymd = normalizeDateToYMD(t.date);
        if (ymd && (!latest || ymd > latest)) {
            latest = ymd;
        }
    }
    return latest;
};

export const buildPeriodFromClosingDate = (closingDateYMD: string): {
    closingYear: number;
    closedPeriod: string;
    nextPeriod: string;
} => {
    const ymd = normalizeDateToYMD(closingDateYMD) || new Date().toISOString().split('T')[0];
    const closingYear = Number(ymd.slice(0, 4)) || new Date().getFullYear();
    return {
        closingYear,
        closedPeriod: `${closingYear - 1}-${closingYear}`,
        nextPeriod: `${closingYear}-${closingYear + 1}`
    };
};

const toFourDigitYear = (yStr: string): number => {
    const n = parseInt(yStr, 10);
    return yStr.length === 2 ? 2000 + n : n;
};

export const parseComptaDisplay = (compta: Pick<Comptabilite, 'name' | 'fiscalPeriod' | 'fiscalYearStart' | 'fiscalYearEnd'>): {
    baseName: string;
    periodLabel: string;
    startYear: number | null;
    endYear: number | null;
} => {
    const trimmed = (compta.name || '').trim();
    const dualYearMatch = trimmed.match(/^(.*?)\s*(\d{2,4})\s*[\/\-]\s*(\d{2,4})$/);
    const baseName = dualYearMatch && dualYearMatch[1].trim()
        ? dualYearMatch[1].trim()
        : trimmed;

    // 1. Explicit fiscalPeriod field takes priority
    if (compta.fiscalPeriod && compta.fiscalPeriod.trim()) {
        const fpMatch = compta.fiscalPeriod.trim().match(/^(\d{2,4})\s*[\/\-]\s*(\d{2,4})$/);
        if (fpMatch) {
            const sY = toFourDigitYear(fpMatch[1]);
            const eY = toFourDigitYear(fpMatch[2]);
            return { baseName, periodLabel: `${sY}-${eY}`, startYear: sY, endYear: eY };
        }
        return { baseName, periodLabel: compta.fiscalPeriod.trim(), startYear: null, endYear: null };
    }

    // 2. Fallback: extract from name suffix (e.g., "Louveteaux 25-26")
    if (dualYearMatch) {
        const sY = toFourDigitYear(dualYearMatch[2]);
        const eY = toFourDigitYear(dualYearMatch[3]);
        return { baseName, periodLabel: `${sY}-${eY}`, startYear: sY, endYear: eY };
    }

    // 3. Fallback: extract from fiscalYearStart / fiscalYearEnd if both exist
    const sMatch = (compta.fiscalYearStart || '').match(/^(\d{4})-/);
    const eMatch = (compta.fiscalYearEnd || '').match(/^(\d{4})-/);
    if (sMatch && eMatch) {
        const sY = Number(sMatch[1]);
        const eY = Number(eMatch[1]);
        return { baseName, periodLabel: `${sY}-${eY}`, startYear: sY, endYear: eY };
    }

    return { baseName, periodLabel: '', startYear: null, endYear: null };
};

export const suggestNextComptaName = (currentName: string): {
    baseName: string;
    detectedPeriod: string;
    suggestedNextPeriod: string;
    suggestedFullName: string;
} => {
    const trimmed = (currentName || '').trim();
    // Match trailing pattern like "25/26", "25-26", "2025/2026", "2025-2026"
    const dualYearMatch = trimmed.match(/^(.*?)\s*(\d{2,4})\s*([\/\-])\s*(\d{2,4})$/);
    if (dualYearMatch) {
        const baseName = dualYearMatch[1].trim() || trimmed;
        const y1Str = dualYearMatch[2];
        const sep = dualYearMatch[3];
        const y2Str = dualYearMatch[4];
        const y1 = parseInt(y1Str, 10);
        const y2 = parseInt(y2Str, 10);
        const nextY1 = (y1 + 1).toString().padStart(y1Str.length, '0');
        const nextY2 = (y2 + 1).toString().padStart(y2Str.length, '0');
        const detectedPeriod = `${y1Str}${sep}${y2Str}`;
        const suggestedNextPeriod = `${nextY1}/${nextY2}`;
        return {
            baseName,
            detectedPeriod,
            suggestedNextPeriod,
            suggestedFullName: `${baseName} ${suggestedNextPeriod}`.trim()
        };
    }

    // Match trailing single year like "2025" or "25"
    const singleYearMatch = trimmed.match(/^(.*?)\s+(\d{4}|\d{2})$/);
    if (singleYearMatch && singleYearMatch[1].trim()) {
        const baseName = singleYearMatch[1].trim();
        const yStr = singleYearMatch[2];
        const y = parseInt(yStr, 10);
        const nextY1 = yStr.length === 4 ? (y % 100) : y;
        const nextY2 = nextY1 + 1;
        const suggestedNextPeriod = `${String(nextY1).padStart(2, '0')}/${String(nextY2).padStart(2, '0')}`;
        return {
            baseName,
            detectedPeriod: yStr,
            suggestedNextPeriod,
            suggestedFullName: `${baseName} ${suggestedNextPeriod}`.trim()
        };
    }

    // No year in current name (e.g. "Groupe", "Louveteaux")
    const nowYear = new Date().getFullYear() % 100;
    const suggestedNextPeriod = `${String(nowYear).padStart(2, '0')}/${String(nowYear + 1).padStart(2, '0')}`;
    return {
        baseName: trimmed || 'Comptabilité',
        detectedPeriod: '',
        suggestedNextPeriod,
        suggestedFullName: `${trimmed || 'Comptabilité'} ${suggestedNextPeriod}`.trim()
    };
};

export const getComptaBalanceSummary = async (orgId: string, comptaId: string): Promise<{
    openingBalance: number;
    totalIncome: number;
    totalExpense: number;
    totalMovements: number;
    closingBalance: number;
    transactionsCount: number;
    accountsCount: number;
    lastTransactionDate: string | null;
}> => {
    const db = getDb();
    const accountsSnap = await getDocs(collection(db, 'organizations', orgId, 'comptabilites', comptaId, 'accounts'));
    const txnsSnap = await getDocs(collection(db, 'organizations', orgId, 'comptabilites', comptaId, 'transactions'));

    const accounts = accountsSnap.docs.map(d => d.data() as Account);
    const transactions = txnsSnap.docs.map(d => d.data() as Transaction);
    const activeTxns = transactions.filter(t => t.status !== TransactionStatus.ARCHIVED);

    const assetAcc = accounts.find(a => a.type === AccountType.ASSET);
    const openingBalance = Number(assetAcc?.initialBalance || 0);

    const totalIncome = activeTxns.filter(t => Number(t.amount) > 0).reduce((s, t) => s + Number(t.amount), 0);
    const totalExpense = activeTxns.filter(t => Number(t.amount) < 0).reduce((s, t) => s + Number(t.amount), 0);
    const totalMovements = totalIncome + totalExpense;

    const rawClosing = assetAcc?.closingBalance !== undefined
        ? Number(assetAcc.closingBalance)
        : openingBalance + totalMovements;
    const closingBalance = Math.round(rawClosing * 100) / 100;

    return {
        openingBalance: Math.round(openingBalance * 100) / 100,
        totalIncome: Math.round(totalIncome * 100) / 100,
        totalExpense: Math.round(totalExpense * 100) / 100,
        totalMovements: Math.round(totalMovements * 100) / 100,
        closingBalance,
        transactionsCount: activeTxns.length,
        accountsCount: accounts.length,
        lastTransactionDate: getLastTransactionDateYMD(activeTxns)
    };
};

export const closeAndRolloverComptabilite = async (options: {
    orgId: string;
    oldComptaId: string;
    newComptaName: string;
    closingDate: string;
    carryOverBalance: number;
    creatorUid: string;
    overrideAccounts?: Account[];
    closedPeriod?: string;
    nextPeriod?: string;
}): Promise<Comptabilite & { movedReceiptsCount?: number }> => {
    const { orgId, oldComptaId, newComptaName, closingDate, carryOverBalance, creatorUid, overrideAccounts } = options;
    const db = getDb();

    const oldComptaRef = doc(db, 'organizations', orgId, 'comptabilites', oldComptaId);
    const oldComptaSnap = await getDoc(oldComptaRef);
    const oldComptaData = oldComptaSnap.exists() ? (oldComptaSnap.data() as Comptabilite) : null;

    const normalizedClosingDate = normalizeDateToYMD(closingDate) || new Date().toISOString().split('T')[0];
    const derivedPeriods = buildPeriodFromClosingDate(normalizedClosingDate);
    const closedPeriod = (options.closedPeriod || derivedPeriods.closedPeriod).trim();
    const nextPeriod = (options.nextPeriod || derivedPeriods.nextPeriod).trim();

    // 1. Archive the old comptabilité with closing date & closed fiscalPeriod
    await updateDoc(oldComptaRef, {
        isArchived: true,
        archivedAt: Date.now(),
        fiscalYearEnd: normalizedClosingDate,
        fiscalPeriod: closedPeriod
    });

    // 2. Create the new comptabilité (starts the day after closingDate so ranges never overlap)
    const newComptaRef = doc(collection(db, 'organizations', orgId, 'comptabilites'));
    const newComptaId = newComptaRef.id;
    const newCompta: Comptabilite = {
        id: newComptaId,
        name: newComptaName.trim(),
        description: oldComptaData?.description || '',
        createdAt: Date.now(),
        createdBy: creatorUid,
        fiscalYearStart: addDaysToYMD(normalizedClosingDate, 1),
        fiscalYearEnd: '',
        fiscalPeriod: nextPeriod,
        currency: oldComptaData?.currency || 'CHF',
        isArchived: false
    };
    await setDoc(newComptaRef, newCompta);

    // 3. Copy accounts into the new comptabilité with carried-over initial balance on ASSET account
    let sourceAccounts: Account[] = [];
    if (overrideAccounts && overrideAccounts.length > 0) {
        sourceAccounts = overrideAccounts;
    } else {
        const accSnap = await getDocs(collection(db, 'organizations', orgId, 'comptabilites', oldComptaId, 'accounts'));
        sourceAccounts = accSnap.docs.map(d => d.data() as Account);
    }

    const roundedCarryOver = Math.round(Number(carryOverBalance || 0) * 100) / 100;
    const hasAssetAccount = sourceAccounts.some(a => a.type === AccountType.ASSET);

    const accountsBatch = writeBatch(db);
    let primaryAssetHandled = false;

    for (const acc of sourceAccounts) {
        const cleanAcc: Record<string, any> = { ...acc };
        delete cleanAcc.closingBalance;

        if (acc.type === AccountType.ASSET && !primaryAssetHandled) {
            primaryAssetHandled = true;
            cleanAcc.initialBalance = roundedCarryOver;
            // Also record closingBalance on old compta's asset account for historical clarity
            const oldAccRef = doc(db, 'organizations', orgId, 'comptabilites', oldComptaId, 'accounts', acc.id);
            accountsBatch.set(oldAccRef, { ...acc, closingBalance: roundedCarryOver }, { merge: true });
        } else if (acc.type === AccountType.LIABILITY) {
            cleanAcc.initialBalance = Number(acc.initialBalance || 0);
        } else {
            // Reset INCOME, EXPENSE, MIXED accounts to 0 for the new fiscal year
            cleanAcc.initialBalance = 0;
        }

        // Remove undefined fields before writing to Firestore
        Object.keys(cleanAcc).forEach(k => {
            if (cleanAcc[k] === undefined) delete cleanAcc[k];
        });

        const newAccRef = doc(db, 'organizations', orgId, 'comptabilites', newComptaId, 'accounts', acc.id);
        accountsBatch.set(newAccRef, cleanAcc);
    }

    if (!hasAssetAccount) {
        const defaultAssetId = 'acc_bank_' + Date.now();
        const defaultAsset: Account = {
            id: defaultAssetId,
            code: '1020',
            label: 'Compte Bancaire',
            description: 'Compte de trésorerie principal',
            type: AccountType.ASSET,
            isMembership: false,
            initialBalance: roundedCarryOver
        };
        const newAccRef = doc(db, 'organizations', orgId, 'comptabilites', newComptaId, 'accounts', defaultAssetId);
        accountsBatch.set(newAccRef, defaultAsset);
    }

    await accountsBatch.commit();

    // 4. Copy AI settings if present
    try {
        const oldAiSnap = await getDoc(doc(db, 'organizations', orgId, 'comptabilites', oldComptaId, 'settings', 'aiConfig'));
        if (oldAiSnap.exists()) {
            await setDoc(doc(db, 'organizations', orgId, 'comptabilites', newComptaId, 'settings', 'aiConfig'), oldAiSnap.data());
        }
    } catch (e) {
        console.warn("Could not copy aiConfig to new compta:", e);
    }

    // 5. Copy member access from old compta to new compta
    try {
        const oldSubMembersSnap = await getDocs(collection(db, 'organizations', orgId, 'comptabilites', oldComptaId, 'members'));
        for (const mDoc of oldSubMembersSnap.docs) {
            await setDoc(doc(db, 'organizations', orgId, 'comptabilites', newComptaId, 'members', mDoc.id), {
                ...mDoc.data(),
                addedAt: Date.now()
            });
        }
        // Ensure creator has access
        await setDoc(doc(db, 'organizations', orgId, 'comptabilites', newComptaId, 'members', creatorUid), {
            role: ComptaRole.CAISSIER,
            uid: creatorUid,
            joinedAt: Date.now()
        }, { merge: true });

        // Update comptaAccess map on organization members who had access to oldComptaId
        const orgMembersSnap = await getDocs(collection(db, 'organizations', orgId, 'members'));
        for (const orgMemDoc of orgMembersSnap.docs) {
            const memData = orgMemDoc.data();
            const existingRole = memData.comptaAccess?.[oldComptaId];
            if (existingRole) {
                await updateDoc(orgMemDoc.ref, {
                    [`comptaAccess.${newComptaId}`]: existingRole
                });
            } else if (orgMemDoc.id === creatorUid || memData.uid === creatorUid) {
                await updateDoc(orgMemDoc.ref, {
                    [`comptaAccess.${newComptaId}`]: ComptaRole.CAISSIER
                });
            }
        }
    } catch (e) {
        console.warn("Could not copy member permissions to new compta:", e);
    }

    // 6. Transfer pending receipts & reimbursements dated AFTER closingDate to the new comptabilité,
    //    and archive the remaining receipts of the closed comptabilité.
    let movedReceiptsCount = 0;
    try {
        const oldReceiptsSnap = await getDocs(collection(db, 'organizations', orgId, 'comptabilites', oldComptaId, 'receipts'));
        const archivedAt = Date.now();
        let receiptsBatch = writeBatch(db);
        let opsInBatch = 0;

        const flushBatchIfNeeded = async () => {
            if (opsInBatch >= 400) {
                await receiptsBatch.commit();
                receiptsBatch = writeBatch(db);
                opsInBatch = 0;
            }
        };

        for (const rDoc of oldReceiptsSnap.docs) {
            const rData = rDoc.data();
            const isPendingReceipt = !rData.linkedTransactionId || rData.reimbursementStatus === 'PENDING';
            const receiptDateYMD = normalizeDateToYMD(rData.extractedDate) || normalizeDateToYMD(rData.uploadDate);

            if (isPendingReceipt && receiptDateYMD && receiptDateYMD > normalizedClosingDate) {
                const newReceiptRef = doc(db, 'organizations', orgId, 'comptabilites', newComptaId, 'receipts', rDoc.id);
                receiptsBatch.set(newReceiptRef, {
                    ...rData,
                    isArchived: false,
                    migratedFromComptaId: oldComptaId,
                    migratedAt: archivedAt
                });
                receiptsBatch.delete(rDoc.ref);
                opsInBatch += 2;
                movedReceiptsCount++;
            } else if (!rData.isArchived) {
                receiptsBatch.update(rDoc.ref, {
                    isArchived: true,
                    archivedAt
                });
                opsInBatch += 1;
            }
            await flushBatchIfNeeded();
        }
        if (opsInBatch > 0) {
            await receiptsBatch.commit();
        }
    } catch (e) {
        console.warn("Could not process receipts during rollover:", e);
    }

    return { ...newCompta, movedReceiptsCount };
};

export const deleteComptabilite = async (orgId: string, comptaId: string): Promise<void> => {
    const db = getDb();
    
    // Recursive delete helper for subcollections
    const deleteSubcollection = async (sub: string) => {
        const snap = await getDocs(collection(db, 'organizations', orgId, 'comptabilites', comptaId, sub));
        const batchDeletes = snap.docs.map(d => deleteDoc(d.ref));
        await Promise.all(batchDeletes);
    };

    // Delete known subcollections
    await deleteSubcollection('accounts');
    await deleteSubcollection('transactions');
    await deleteSubcollection('categories');
    await deleteSubcollection('members');
    await deleteSubcollection('receipts');
    await deleteSubcollection('rentals');
    await deleteSubcollection('settings');

    // Clean up stale comptaAccess entries on organization members
    try {
        const orgMembersSnap = await getDocs(collection(db, 'organizations', orgId, 'members'));
        const cleanupPromises = orgMembersSnap.docs
            .filter(d => {
                const access = d.data()?.comptaAccess;
                return access && typeof access === 'object' && comptaId in access;
            })
            .map(d => updateDoc(d.ref, { [`comptaAccess.${comptaId}`]: deleteField() }));
        if (cleanupPromises.length > 0) {
            await Promise.all(cleanupPromises);
        }
    } catch (e) {
        console.warn("Could not clean up comptaAccess references after deletion:", e);
    }

    // Delete the main compta document
    await deleteDoc(doc(db, 'organizations', orgId, 'comptabilites', comptaId));
}

export const toggleArchiveComptabilite = async (orgId: string, comptaId: string, isArchived: boolean): Promise<void> => {
    const db = getDb();
    const data: Record<string, any> = { isArchived };
    if (isArchived) {
        data.archivedAt = Date.now();
    } else {
        data.archivedAt = 0;
    }
    await updateDoc(doc(db, 'organizations', orgId, 'comptabilites', comptaId), data);
}

export const toggleSuspendComptabilite = async (orgId: string, comptaId: string, isSuspended: boolean): Promise<void> => {
    const db = getDb();
    const data: Record<string, any> = {
        isSuspended,
        suspendedAt: isSuspended ? Date.now() : 0
    };
    await updateDoc(doc(db, 'organizations', orgId, 'comptabilites', comptaId), data);
}

export const listComptabilites = async (orgId: string): Promise<Comptabilite[]> => {
    const db = getDb();
    const snapshot = await getDocs(collection(db, 'organizations', orgId, 'comptabilites'));
    return snapshot.docs.map(doc => ({ ...(doc.data() as Comptabilite), id: doc.id }));
}

/**
 * WEB-03 — Transfère une pièce justificative d'une comptabilité vers une autre de la même organisation.
 * Déplacement atomique (runTransaction) : création dans la cible + suppression dans la source,
 * avec ajout de `transferRequest` (traçabilité de l'origine et de l'auteur) et de l'historique d'audit.
 * Le fichier Storage n'est pas déplacé : son URL de téléchargement reste valide.
 */
export const transferReceiptToComptabilite = async (
    orgId: string,
    fromComptaId: string,
    toComptaId: string,
    receipt: Pick<Receipt, 'id'>,
    requestedBy: TransferActor,
    note?: string,
    options?: { isReturn?: boolean }
): Promise<Receipt> => {
    const db = getDb();
    return runTransaction(db, async (transaction) => {
        const adapter: TransferTxAdapter = {
            get: async (segments) => {
                const snap = await transaction.get(doc(db, segments.join('/')));
                return { exists: snap.exists(), data: snap.exists() ? snap.data() : undefined };
            },
            set: (segments, data) => {
                transaction.set(doc(db, segments.join('/')), JSON.parse(JSON.stringify(data)));
            },
            delete: (segments) => {
                transaction.delete(doc(db, segments.join('/')));
            }
        };
        return performReceiptTransfer(adapter, {
            orgId,
            fromComptaId,
            toComptaId,
            receiptId: receipt.id,
            requestedBy,
            note,
            isReturn: options?.isReturn === true,
            now: Date.now()
        });
    });
}

export const generateInviteLink = async (orgId: string, forceNew = false): Promise<string> => {
    const db = getDb();
    const privateRef = doc(db, 'organizations', orgId, 'private', 'invite');
    const org = await getOrganization(orgId);
    let existingCode = '';
    try {
        const privSnap = await getDoc(privateRef);
        if (privSnap.exists() && typeof privSnap.data().inviteCode === 'string') {
            existingCode = privSnap.data().inviteCode.trim();
        }
    } catch {
        // ignorer si absent
    }
    if (!existingCode && typeof org?.inviteCode === 'string' && org.inviteCode.trim()) {
        existingCode = org.inviteCode.trim();
    }

    if (!forceNew && existingCode) {
        try {
            await setDoc(privateRef, { inviteCode: existingCode, updatedAt: Date.now() }, { merge: true });
            await setDoc(doc(db, 'inviteCodes', existingCode), {
                orgId,
                orgName: org?.name || orgId,
                updatedAt: Date.now()
            }, { merge: true });
        } catch {
            // Un caissier non-admin peut lire le code existant sans réécrire private/invite ni inviteCodes
        }
        return existingCode;
    }

    if (existingCode) {
        try {
            await deleteDoc(doc(db, 'inviteCodes', existingCode));
        } catch {
            // ignorer si absent
        }
    }

    const newCode = generateSecureInviteCode();
    await setDoc(privateRef, { inviteCode: newCode, updatedAt: Date.now() });
    await setDoc(doc(db, 'inviteCodes', newCode), {
        orgId,
        orgName: org?.name || orgId,
        createdAt: Date.now()
    });
    if (org?.inviteCode) {
        try {
            await updateDoc(doc(db, 'organizations', orgId), { inviteCode: deleteField() });
        } catch {
            // ignorer si non modifiable
        }
    }
    return newCode;
}

export const getCustomFields = async (orgId: string): Promise<CustomField[]> => {
    const org = await getOrganization(orgId);
    return org?.customFields || [];
}

export const updateCustomFields = async (orgId: string, fields: CustomField[]): Promise<void> => {
    const db = getDb();
    await updateDoc(doc(db, 'organizations', orgId), { customFields: fields });
}

export const listInvitations = async (orgId: string): Promise<Invitation[]> => {
    const db = getDb();
    const [invSnap, membersSnap] = await Promise.all([
        getDocs(query(collection(db, 'organizations', orgId, 'invitations'), where('status', '==', 'pending'))),
        getDocs(collection(db, 'organizations', orgId, 'members'))
    ]);

    const approvedEmails = new Set<string>();
    const approvedUids = new Set<string>();
    membersSnap.docs.forEach(mDoc => {
        const m = mDoc.data();
        if (m.status !== 'rejected' && m.status !== 'pending') {
            if (m.email) approvedEmails.add(String(m.email).trim().toLowerCase());
            if (m.uid) approvedUids.add(String(m.uid));
            approvedUids.add(mDoc.id);
            approvedEmails.add(mDoc.id.toLowerCase());
        }
    });

    const pendingInvites: Invitation[] = [];
    for (const invDoc of invSnap.docs) {
        const inv = { ...(invDoc.data() as Invitation), id: invDoc.id };
        const invEmail = (inv.email || '').trim().toLowerCase();
        const isAlreadyApproved =
            (invEmail && approvedEmails.has(invEmail)) ||
            (inv.uid && approvedUids.has(inv.uid));

        if (isAlreadyApproved) {
            // Auto-clean stale pending invitation for a member who was already validated via direct role assignment
            try {
                await updateDoc(invDoc.ref, { status: 'approved' });
            } catch (e) {
                console.warn("Could not auto-approve stale invitation:", e);
            }
        } else {
            pendingInvites.push(inv);
        }
    }

    return pendingInvites;
}

export const approveInvitation = async (orgId: string, inviteId: string, uid: string): Promise<void> => {
    const db = getDb();
    
    // Update invitation status
    const inviteRef = doc(db, 'organizations', orgId, 'invitations', inviteId);
    await updateDoc(inviteRef, { status: 'approved', reviewedBy: uid });
    
    // Add user to org members
    const inviteSnap = await getDoc(inviteRef);
    if (inviteSnap.exists()) {
        const inviteData = inviteSnap.data() as Invitation;
        const memberRef = doc(db, 'organizations', orgId, 'members', inviteData.uid);
        await setDoc(memberRef, {
            uid: inviteData.uid,
            role: OrgRole.MEMBER,
            email: inviteData.email,
            firstName: inviteData.firstName,
            lastName: inviteData.lastName,
            customFields: inviteData.customFields,
            status: 'approved',
            joinedAt: Date.now(),
            approvedBy: uid
        });
    }
}

export const approveInvitationWithAccess = async (
    orgId: string, 
    inviteId: string, 
    reviewerUid: string, 
    comptaAccess: Record<string, ComptaRole>
): Promise<void> => {
    const db = getDb();
    
    // Update invitation status
    const inviteRef = doc(db, 'organizations', orgId, 'invitations', inviteId);
    await updateDoc(inviteRef, { status: 'approved', reviewedBy: reviewerUid });
    
    // Add user to org members with comptaAccess
    const inviteSnap = await getDoc(inviteRef);
    if (inviteSnap.exists()) {
        const inviteData = inviteSnap.data() as Invitation;
        const displayName = `${inviteData.firstName || ''} ${inviteData.lastName || ''}`.trim() || inviteData.email.split('@')[0];
        
        await setMemberComptaAccess(
            orgId,
            inviteData.email,
            comptaAccess,
            OrgRole.MEMBER,
            displayName
        );

        if (inviteData.uid) {
            const memberRef = doc(db, 'organizations', orgId, 'members', inviteData.uid);
            await setDoc(memberRef, {
                uid: inviteData.uid,
                role: OrgRole.MEMBER,
                email: inviteData.email,
                firstName: inviteData.firstName,
                lastName: inviteData.lastName,
                customFields: inviteData.customFields || {},
                status: 'approved',
                joinedAt: Date.now(),
                approvedBy: reviewerUid,
                displayName,
                comptaAccess
            }, { merge: true });
        }
    }
};

export const rejectInvitation = async (orgId: string, inviteId: string, uid: string): Promise<void> => {
    const db = getDb();
    await updateDoc(doc(db, 'organizations', orgId, 'invitations', inviteId), { status: 'rejected', reviewedBy: uid });
};

export const getUserPendingInvitations = async (email: string): Promise<Array<{ orgId: string; orgName: string; inviteId: string; requestedAt: number }>> => {
    const db = getDb();
    const result: Array<{ orgId: string; orgName: string; inviteId: string; requestedAt: number }> = [];
    const normalizedEmail = email.trim().toLowerCase();

    try {
        const invitesQuery = query(collectionGroup(db, 'invitations'), where('email', '==', normalizedEmail), where('status', '==', 'pending'));
        const snap = await getDocs(invitesQuery);
        for (const d of snap.docs) {
            const data = d.data();
            const pathParts = d.ref.path.split('/');
            // organizations/{orgId}/invitations/{inviteId}
            if (pathParts.length >= 2) {
                const orgId = pathParts[1];
                const orgSnap = await getDoc(doc(db, 'organizations', orgId));
                result.push({
                    orgId,
                    orgName: orgSnap.exists() ? (orgSnap.data() as Organization).name : orgId,
                    inviteId: d.id,
                    requestedAt: data.requestedAt || Date.now()
                });
            }
        }
    } catch (e) {
        console.error("Error querying user pending invitations", e);
    }
    return result;
};

export const requestToJoinOrganization = async (
    orgId: string,
    user: { uid: string; email: string; displayName?: string; firstName?: string; lastName?: string },
    customFields: Record<string, string> = {}
): Promise<string> => {
    return createInvitation(orgId, {
        orgId,
        uid: user.uid,
        email: user.email,
        firstName: user.firstName || (user.displayName ? user.displayName.split(' ')[0] : ''),
        lastName: user.lastName || (user.displayName ? user.displayName.split(' ').slice(1).join(' ') : ''),
        customFields
    });
};

export const addMemberToCompta = async (orgId: string, comptaId: string, uid: string, role: ComptaRole): Promise<void> => {
    const db = getDb();
    await setDoc(doc(db, 'organizations', orgId, 'comptabilites', comptaId, 'members', uid), {
        uid,
        role,
        addedAt: Date.now()
    });
}

export const removeMemberFromCompta = async (orgId: string, comptaId: string, uid: string): Promise<void> => {
    const db = getDb();
    await deleteDoc(doc(db, 'organizations', orgId, 'comptabilites', comptaId, 'members', uid));
}

export const updateMemberRole = async (orgId: string, comptaId: string, uid: string, newRole: ComptaRole): Promise<void> => {
    const db = getDb();
    await updateDoc(doc(db, 'organizations', orgId, 'comptabilites', comptaId, 'members', uid), { role: newRole });
}

export const getOrganizationByInviteCode = async (inviteCode: string): Promise<Organization | null> => {
    const cleanCode = typeof inviteCode === 'string' ? inviteCode.trim() : '';
    if (!cleanCode) return null;
    const db = getDb();
    try {
        const codeSnap = await getDoc(doc(db, 'inviteCodes', cleanCode));
        if (codeSnap.exists()) {
            const orgId = codeSnap.data()?.orgId;
            if (typeof orgId === 'string' && orgId) {
                return await getOrganization(orgId);
            }
        }
    } catch {
        // Fallback pour anciens documents pendant la transition
    }
    const q = query(collection(db, 'organizations'), where('inviteCode', '==', cleanCode));
    const snapshot = await getDocs(q);
    if (!snapshot.empty) {
        return { ...(snapshot.docs[0].data() as Organization), id: snapshot.docs[0].id };
    }
    return null;
}

export const createInvitation = async (orgId: string, inviteData: Omit<Invitation, 'id' | 'requestedAt' | 'status'>): Promise<string> => {
    const db = getDb();
    const inviteRef = doc(collection(db, 'organizations', orgId, 'invitations'));
    
    const newInvite: Invitation = {
        ...inviteData,
        id: inviteRef.id,
        status: 'pending',
        requestedAt: Date.now()
    };

    await setDoc(inviteRef, newInvite);
    return inviteRef.id;
}

export const listAllOrganizations = async (): Promise<Organization[]> => {
    const db = getDb();
    const snapshot = await getDocs(collection(db, 'organizations'));
    return snapshot.docs.map(doc => ({ ...(doc.data() as Organization), id: doc.id }));
}

export const setMemberComptaAccess = async (
    orgId: string,
    email: string,
    comptaAccess: Record<string, ComptaRole>,
    role: OrgRole = OrgRole.MEMBER,
    displayName?: string,
    knownUid?: string
): Promise<void> => {
    const db = getDb();
    const normalizedEmail = email.trim().toLowerCase();
    
    // Check if user already exists in users collection
    let existingUid: string | undefined = knownUid || undefined;
    if (!existingUid) {
        try {
            const usersSnap = await getDocs(
                query(collection(db, 'users'), where('orgId', '==', orgId), where('email', '==', normalizedEmail))
            );
            if (!usersSnap.empty) {
                existingUid = usersSnap.docs[0].id;
            }
        } catch {
            // Ignorer si la lecture /users est restreinte
        }
    }

    const memberDocId = existingUid || normalizedEmail;

    // Enforce between 1 and 2 admins per organization (min 1, max 2)
    const currentMembersSnap = await getDocs(collection(db, 'organizations', orgId, 'members'));
    const otherAdminEmails = new Set<string>();
    let wasCurrentUserAdmin = false;
    for (const mDoc of currentMembersSnap.docs) {
        const mData = mDoc.data();
        if (mData.role === OrgRole.ADMIN && mData.status !== 'rejected') {
            const mEmail = (mData.email || '').trim().toLowerCase();
            const mUid = mData.uid || mDoc.id;
            const isSameUser =
                (mEmail && mEmail === normalizedEmail) ||
                (existingUid && mUid === existingUid) ||
                mDoc.id === memberDocId;
            if (isSameUser) {
                wasCurrentUserAdmin = true;
            } else {
                otherAdminEmails.add(mEmail || mUid);
            }
        }
    }

    if (role === OrgRole.ADMIN || (role as string) === 'admin') {
        if (otherAdminEmails.size >= 2) {
            throw new Error("Limite atteinte : il ne peut y avoir que 2 administrateurs maximum par association.");
        }
    } else if (wasCurrentUserAdmin && otherAdminEmails.size === 0) {
        throw new Error("Action impossible : il doit toujours y avoir au moins 1 administrateur dans l'association (0 admin n'est pas autorisé). Nommez d'abord un autre administrateur.");
    }

    // Clean up any duplicate member documents for the same user (e.g. legacy email-keyed doc vs UID-keyed doc)
    for (const mDoc of currentMembersSnap.docs) {
        if (mDoc.id === memberDocId) continue;
        const mData = mDoc.data();
        const mEmail = (mData.email || '').trim().toLowerCase();
        const mUid = mData.uid || '';
        const isDuplicateForSameUser =
            mDoc.id.toLowerCase() === normalizedEmail ||
            (mEmail && mEmail === normalizedEmail) ||
            (existingUid && (mUid === existingUid || mDoc.id === existingUid));
        if (isDuplicateForSameUser) {
            try {
                await deleteDoc(mDoc.ref);
            } catch (e) {
                console.warn("Could not clean up duplicate member doc:", e);
            }
        }
    }

    // Save in organizations/{orgId}/members/{memberDocId}
    // First merge base fields, then explicitly overwrite comptaAccess so removed keys are not kept by deep-merge
    const memberRef = doc(db, 'organizations', orgId, 'members', memberDocId);
    await setDoc(memberRef, {
        email: normalizedEmail,
        uid: existingUid || null,
        role,
        status: 'approved',
        joinedAt: Date.now(),
        displayName: displayName || normalizedEmail.split('@')[0],
        comptaAccess
    }, { merge: true });
    await updateDoc(memberRef, { comptaAccess });

    // Sync compta members in subcollections (add active roles, remove revoked ones)
    if (existingUid) {
        const allComptasSnap = await getDocs(collection(db, 'organizations', orgId, 'comptabilites'));
        for (const cDoc of allComptasSnap.docs) {
            const cId = cDoc.id;
            const cRole = comptaAccess[cId];
            const subMemberRef = doc(db, 'organizations', orgId, 'comptabilites', cId, 'members', existingUid);
            if (cRole && (cRole as string) !== 'none') {
                await setDoc(subMemberRef, {
                    uid: existingUid,
                    role: cRole,
                    email: normalizedEmail,
                    addedAt: Date.now()
                });
            } else {
                try {
                    await deleteDoc(subMemberRef);
                } catch (e) {
                    // Ignore if didn't exist
                }
            }
        }
    }

    // Auto-approve any pending invitation for this user so 'en attente' badge disappears immediately
    try {
        const pendingSnap = await getDocs(query(collection(db, 'organizations', orgId, 'invitations'), where('status', '==', 'pending')));
        for (const invDoc of pendingSnap.docs) {
            const invData = invDoc.data();
            const matchEmail = (invData.email || '').trim().toLowerCase() === normalizedEmail;
            const matchUid = existingUid && invData.uid === existingUid;
            if (matchEmail || matchUid) {
                await updateDoc(invDoc.ref, { status: 'approved' });
            }
        }
    } catch (e) {
        console.warn("Could not auto-approve pending invitations:", e);
    }
};

export const listComptaMembers = async (
    orgId: string,
    comptaId: string
): Promise<Array<{ uid: string; email?: string; role: ComptaRole }>> => {
    const db = getDb();
    const snap = await getDocs(collection(db, 'organizations', orgId, 'comptabilites', comptaId, 'members'));
    return snap.docs.map(d => {
        const data = d.data();
        return {
            uid: typeof data.uid === 'string' && data.uid ? data.uid : d.id,
            email: typeof data.email === 'string' ? data.email.trim().toLowerCase() : undefined,
            role: (typeof data.role === 'string' ? data.role.trim().toLowerCase() : ComptaRole.COMPTABLE) as ComptaRole,
        };
    });
};

export const setSingleComptaMemberAccess = async (
    orgId: string,
    comptaId: string,
    email: string,
    comptaRole: ComptaRole | 'none',
    displayName?: string,
    knownUid?: string
): Promise<void> => {
    const db = getDb();
    const normalizedEmail = email.trim().toLowerCase();

    let existingUid: string | undefined = knownUid || undefined;
    if (!existingUid) {
        try {
            const usersSnap = await getDocs(
                query(collection(db, 'users'), where('orgId', '==', orgId), where('email', '==', normalizedEmail))
            );
            if (!usersSnap.empty) {
                existingUid = usersSnap.docs[0].id;
            }
        } catch {
            // Ignorer si la lecture /users est restreinte (caissier non-admin)
        }
    }

    if (!existingUid) {
        try {
            const orgMembers = await listOrganizationMembers(orgId);
            const matched = orgMembers.find(
                m => (m.email || '').trim().toLowerCase() === normalizedEmail && (m.uid || m.id)
            );
            if (matched) {
                const candidateUid = matched.uid || matched.id;
                if (candidateUid && !candidateUid.includes('@')) {
                    existingUid = candidateUid;
                }
            }
        } catch {
            // Ignorer
        }
    }

    // 1. Écrire d'abord dans comptabilites/{comptaId}/members/{uid} (autorisé aux Caissiers/Comptables)
    let savedInComptaSubcollection = false;
    if (existingUid) {
        const subMemberRef = doc(db, 'organizations', orgId, 'comptabilites', comptaId, 'members', existingUid);
        if (comptaRole !== 'none') {
            await setDoc(subMemberRef, {
                uid: existingUid,
                role: comptaRole,
                email: normalizedEmail,
                addedAt: Date.now()
            });
        } else {
            try {
                await deleteDoc(subMemberRef);
            } catch (e) {
                // ignore
            }
        }
        savedInComptaSubcollection = true;
    }

    // 2. Synchroniser organizations/{orgId}/members/{memberDocId} (réservé aux Admins d'organisation)
    const memberDocId = existingUid || normalizedEmail;
    const memberRef = doc(db, 'organizations', orgId, 'members', memberDocId);
    try {
        const existingMemberSnap = await getDoc(memberRef);

        let currentComptaAccess: Record<string, ComptaRole> = {};
        let existingOrgRole: OrgRole = OrgRole.MEMBER;
        let existingDisplayName = displayName || normalizedEmail.split('@')[0];

        if (existingMemberSnap.exists()) {
            const data = existingMemberSnap.data();
            currentComptaAccess = { ...(data.comptaAccess || {}) };
            existingOrgRole = data.role || OrgRole.MEMBER;
            existingDisplayName = displayName || data.displayName || existingDisplayName;
        } else if (existingUid && existingUid !== normalizedEmail) {
            const legacyEmailRef = doc(db, 'organizations', orgId, 'members', normalizedEmail);
            const legacySnap = await getDoc(legacyEmailRef);
            if (legacySnap.exists()) {
                const data = legacySnap.data();
                currentComptaAccess = { ...(data.comptaAccess || {}) };
                existingOrgRole = data.role || OrgRole.MEMBER;
                existingDisplayName = displayName || data.displayName || existingDisplayName;
                try {
                    await deleteDoc(legacyEmailRef);
                } catch (e) {
                    // ignore
                }
            }
        }

        if (comptaRole === 'none') {
            delete currentComptaAccess[comptaId];
        } else {
            currentComptaAccess[comptaId] = comptaRole;
        }

        await setDoc(memberRef, {
            email: normalizedEmail,
            uid: existingUid || null,
            role: existingOrgRole,
            status: 'approved',
            joinedAt: existingMemberSnap.exists() ? (existingMemberSnap.data().joinedAt || Date.now()) : Date.now(),
            displayName: existingDisplayName,
            comptaAccess: currentComptaAccess
        }, { merge: true });
        await updateDoc(memberRef, { comptaAccess: currentComptaAccess });
    } catch (orgMemErr) {
        if (!savedInComptaSubcollection) {
            throw new Error(
                "Cet utilisateur doit d'abord être inscrit dans l'association (sélectionnez-le dans la liste des inscrits ou demandez à un administrateur)."
            );
        }
        // Pour un caissier non-admin, l'accès est déjà enregistré dans comptabilites/{comptaId}/members/{uid}
        console.warn("Sync org member doc skipped (non-admin caissier):", orgMemErr);
    }

    // Auto-approve any pending invitation for this user
    try {
        const pendingSnap = await getDocs(query(collection(db, 'organizations', orgId, 'invitations'), where('status', '==', 'pending')));
        for (const invDoc of pendingSnap.docs) {
            const invData = invDoc.data();
            const matchEmail = (invData.email || '').trim().toLowerCase() === normalizedEmail;
            const matchUid = existingUid && invData.uid === existingUid;
            if (matchEmail || matchUid) {
                await updateDoc(invDoc.ref, { status: 'approved' });
            }
        }
    } catch (e) {
        console.warn("Could not auto-approve pending invitations:", e);
    }
};

export const listOrganizationMembers = async (orgId: string): Promise<OrganizationMember[]> => {
    const db = getDb();
    const snapshot = await getDocs(collection(db, 'organizations', orgId, 'members'));
    const rawMembers = snapshot.docs.map(d => {
        const data = d.data();
        return {
            id: d.id,
            ...data,
            email: typeof data.email === 'string' ? data.email.trim().toLowerCase() : ''
        } as OrganizationMember;
    });

    // Deduplicate and merge comptaAccess if multiple docs exist for the same user (e.g. legacy email doc + uid doc)
    const mergedByKey = new Map<string, OrganizationMember>();
    for (const m of rawMembers) {
        const emailKey = (m.email || '').trim().toLowerCase();
        const uidKey = m.uid || m.id || '';
        // Find if already present by email or uid
        let existingKey: string | undefined;
        for (const [k, existing] of mergedByKey.entries()) {
            const exEmail = (existing.email || '').trim().toLowerCase();
            const exUid = existing.uid || existing.id || '';
            if ((emailKey && exEmail && emailKey === exEmail) || (uidKey && exUid && uidKey === exUid)) {
                existingKey = k;
                break;
            }
        }

        if (!existingKey) {
            const key = emailKey || uidKey || `unknown-${generateSecureHexToken(8)}`;
            mergedByKey.set(key, {
                ...m,
                comptaAccess: { ...(m.comptaAccess || {}) }
            });
        } else {
            const prev = mergedByKey.get(existingKey)!;
            const mergedAccess = {
                ...(prev.comptaAccess || {}),
                ...(m.comptaAccess || {})
            };
            const mergedRole =
                prev.role === OrgRole.ADMIN || m.role === OrgRole.ADMIN
                    ? OrgRole.ADMIN
                    : prev.role || m.role || OrgRole.MEMBER;
            mergedByKey.set(existingKey, {
                ...prev,
                ...m,
                id: m.uid ? (m.id || prev.id) : (prev.id || m.id),
                uid: m.uid || prev.uid,
                email: emailKey || prev.email || '',
                displayName: m.displayName || prev.displayName,
                role: mergedRole,
                comptaAccess: mergedAccess
            });
        }
    }

    return Array.from(mergedByKey.values());
};

export const removeOrganizationMember = async (orgId: string, memberId: string): Promise<void> => {
    const db = getDb();
    const memberRef = doc(db, 'organizations', orgId, 'members', memberId);
    const memberSnap = await getDoc(memberRef);
    const memberData = memberSnap.exists() ? memberSnap.data() : null;
    const uid = memberData ? (memberData.uid || memberId) : memberId;

    if (memberData?.role === OrgRole.ADMIN) {
        const currentMembersSnap = await getDocs(collection(db, 'organizations', orgId, 'members'));
        const otherAdmins = currentMembersSnap.docs.filter(d => {
            if (d.id === memberId) return false;
            const data = d.data();
            return data.role === OrgRole.ADMIN && data.status !== 'rejected';
        });
        if (otherAdmins.length === 0) {
            throw new Error("Action impossible : il doit toujours rester au moins 1 administrateur dans l'association.");
        }
    }

    await deleteDoc(memberRef);

    // Also revoke access in all comptabilites subcollections of this org
    try {
        const comptasSnap = await getDocs(collection(db, 'organizations', orgId, 'comptabilites'));
        for (const cDoc of comptasSnap.docs) {
            await deleteDoc(doc(db, 'organizations', orgId, 'comptabilites', cDoc.id, 'members', uid));
        }
    } catch (e) {
        console.warn("Could not clean up compta subcollection members:", e);
    }
};

export const getUserOrganizations = async (uid: string, userEmail?: string): Promise<Organization[]> => {
    const db = getDb();
    const result: Organization[] = [];
    const seenOrgIds = new Set<string>();

    const normalizedEmail = userEmail?.trim().toLowerCase();

    try {
        const orgsSnap = await getDocs(collection(db, 'organizations'));
        for (const orgDoc of orgsSnap.docs) {
            const orgData = { ...(orgDoc.data() as Organization), id: orgDoc.id };
            const orgId = orgDoc.id;

            // 1. User is creator or designated admin by email
            const isCreator = orgData.createdBy === uid;
            const isAdminByEmail = normalizedEmail && orgData.adminEmail && orgData.adminEmail.trim().toLowerCase() === normalizedEmail;
            if (isCreator || isAdminByEmail) {
                seenOrgIds.add(orgId);
                result.push(orgData);
                continue;
            }

            // 2. Check organizations/{orgId}/members by point reads on uid & normalizedEmail
            let isApprovedMember = false;
            const checkMemberDoc = async (docId: string): Promise<boolean> => {
                try {
                    const snap = await getDoc(doc(db, 'organizations', orgId, 'members', docId));
                    if (!snap.exists()) return false;
                    const m = snap.data();
                    return m.status !== 'rejected' && m.status !== 'pending';
                } catch {
                    return false;
                }
            };
            isApprovedMember = await checkMemberDoc(uid);
            if (!isApprovedMember && normalizedEmail && normalizedEmail !== uid) {
                isApprovedMember = await checkMemberDoc(normalizedEmail);
            }

            if (isApprovedMember) {
                seenOrgIds.add(orgId);
                result.push(orgData);
                continue;
            }

            // 3. Check if user has direct access to at least one comptabilite in this org
            const comptasSnap = await getDocs(collection(db, 'organizations', orgId, 'comptabilites'));
            for (const cDoc of comptasSnap.docs) {
                const cMemberSnap = await getDoc(doc(db, 'organizations', orgId, 'comptabilites', cDoc.id, 'members', uid));
                if (cMemberSnap.exists()) {
                    seenOrgIds.add(orgId);
                    result.push(orgData);
                    break;
                }
            }
        }
    } catch (error) {
        console.error("Error fetching user organizations: ", error);
    }
    return result;
};
